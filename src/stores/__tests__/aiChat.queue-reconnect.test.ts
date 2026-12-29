/**
 * 运行中排队插话 × 切页签/切会话/重连对账回归。
 *
 * 背景：排队消息只存在前端内存（queuedBySession + 本地 queued 气泡），从未
 * 发给后端。keep-alive 切页签会 suspendStream 关闭 SSE；离开期间回合结束会
 * 错过 session.idle。切回时重连对账发现 idle 后，旧实现既没有补调
 * _drainQueue，又用服务端持久化窗口整替 messages 把本地排队气泡覆盖掉——
 * 消息既消失也永远不会发送。
 */
import { describe, it, expect, beforeEach, vi } from 'vitest'
import { setActivePinia, createPinia } from 'pinia'

vi.mock('@/api/aiChat', () => ({
  createSession: vi.fn(),
  listSessions: vi.fn().mockResolvedValue({ sessions: [] }),
  getRunningSessions: vi.fn().mockResolvedValue({ sessions: [] }),
  renameSession: vi.fn(),
  createSessionGroup: vi.fn(),
  renameSessionGroup: vi.fn(),
  deleteSessionGroup: vi.fn(),
  moveSessionToGroup: vi.fn(),
  pinSession: vi.fn(),
  setPermissionMode: vi.fn(),
  closeSession: vi.fn(),
  reopenSession: vi.fn(),
  deleteSession: vi.fn(),
  clearSession: vi.fn(),
  getMessages: vi.fn().mockResolvedValue({ messages: [] }),
  sendMessage: vi.fn(),
  setMessageFeedback: vi.fn(),
  uploadFile: vi.fn(),
  uploadSkill: vi.fn(),
  listFiles: vi.fn().mockResolvedValue({ files: [] }),
  searchFiles: vi.fn(),
  getChanges: vi.fn().mockResolvedValue({ changes: [], ok: true }),
  getMcpServices: vi.fn().mockResolvedValue({ servers: [] }),
  getCommands: vi.fn().mockResolvedValue({ commands: [], skills: [] }),
  postCommand: vi.fn(),
  abortSession: vi.fn(),
  undoToMessage: vi.fn(),
  redoSession: vi.fn(),
  forkSession: vi.fn(),
  getForkJob: vi.fn(),
  compactSession: vi.fn(),
  getSubtaskMessages: vi.fn(),
  getLspFormatter: vi.fn(),
  getPendingQuestion: vi.fn().mockResolvedValue({ data: null }),
  replyQuestion: vi.fn(),
  rejectQuestion: vi.fn(),
  getPendingPermission: vi.fn().mockResolvedValue({ data: null }),
  replyPermission: vi.fn(),
  getSessionSkillFit: vi.fn().mockResolvedValue({ data: null }),
  getRuntimeState: vi.fn(),
  getSessionToolCalls: vi.fn().mockResolvedValue({ toolCalls: [] }),
  getTurns: vi.fn().mockResolvedValue({ turns: [] }),
  createEventStream: vi.fn(),
  downloadFileUrl: vi.fn(),
}))

import { useAiChatStore } from '../aiChat'
import * as api from '@/api/aiChat'

const SID = 'sess_1'

function userMsg(id: string, text: string, extra: Record<string, unknown> = {}) {
  return { id, role: 'user', content: [{ type: 'text', text }], seq: 1, ...extra }
}

function assistantMsg(id: string, text: string, seq = 2) {
  return { id, role: 'assistant', content: [{ type: 'text', text }], seq }
}

beforeEach(() => {
  setActivePinia(createPinia())
  vi.clearAllMocks()
  localStorage.clear()
})

describe('queued message across tab switch (suspend/resume SSE)', () => {
  it('切走期间回合结束：重连对账后保留气泡并补发排队消息', async () => {
    vi.mocked(api.createSession).mockResolvedValue({ id: SID, title: '新会话' } as never)
    const serverHistory = [
      userMsg('m-u1', 'first'),
      assistantMsg('m-a1', 'answer', 2),
    ]
    vi.mocked(api.getMessages)
      .mockResolvedValueOnce({ messages: [] } as never)  // startNewSession
      .mockResolvedValue({ messages: serverHistory } as never)
    vi.mocked(api.sendMessage)
      .mockResolvedValueOnce({ messageId: 'm-u1', model: null, agent: null } as never)
      .mockResolvedValueOnce({ messageId: 'm-u2', model: null, agent: null } as never)
    vi.mocked(api.getRuntimeState).mockResolvedValue({
      sessionId: SID, sessionStatus: 'active', turnStatus: 'idle',
      opencodeSessionId: 'oc_1', lastMessageId: 'm-a1', error: null,
    } as never)

    let handlers: any
    vi.mocked(api.createEventStream).mockImplementation((_id: string, h: any) => {
      handlers = h
      return { close: vi.fn() }
    })

    const s = useAiChatStore()
    await s.startNewSession()
    await s.sendUserMessage('first')
    expect(s.streaming[SID]).toBe(true)

    await s.sendUserMessage('queued follow-up')
    expect(s.queuedBySession[SID]).toHaveLength(1)
    expect(s.messages[SID].some(m => m.queued)).toBe(true)

    // 点击其他页签：keep-alive deactivated → 关闭 SSE；离开期间回合在服务端结束
    s.suspendStream()
    // 切回：重连 SSE → onStatus('open') 先 drain（streaming 本地仍为 true 被拦），
    // 再 _syncAfterReconnect 查 runtime-state 发现 idle
    s.resumeStream()
    handlers.onStatus('open')

    await vi.waitFor(() => {
      expect(api.sendMessage).toHaveBeenCalledTimes(2)
    })
    expect(api.sendMessage).toHaveBeenLastCalledWith(
      SID, 'queued follow-up', [], '', '', [], '')
    expect(s.queuedBySession[SID]).toHaveLength(0)
    expect(s.messages[SID].map(m => m.id)).toEqual(['m-u1', 'm-a1', 'm-u2'])
    expect(s.messages[SID].some(m => m.queued)).toBe(false)
  })
})

describe('history adoption keeps pending queued bubbles', () => {
  it('openSession 重拉服务端历史时保留未发送的排队气泡', async () => {
    vi.mocked(api.getMessages).mockResolvedValue({
      messages: [userMsg('m-u1', 'first'), assistantMsg('m-a1', 'answer', 2)],
    } as never)

    const s = useAiChatStore()
    s.activeSessionId = 'other_session'
    s.messages[SID] = [
      userMsg('m-u1', 'first'),
      assistantMsg('m-a1', 'answer', 2),
      userMsg('local_q1', 'queued', { queued: true }),
    ] as never
    s.queuedBySession[SID] = [{ localId: 'local_q1', content: 'queued', paths: [] }]

    await s.openSession(SID, { stream: false })

    expect(s.messages[SID].map(m => m.id)).toEqual(['m-u1', 'm-a1', 'local_q1'])
    expect(s.messages[SID][2].queued).toBe(true)
  })

  it('_reloadPersisted 在内存含排队气泡时仍收敛持久化终态且不丢气泡', async () => {
    vi.mocked(api.getMessages).mockResolvedValue({
      messages: [userMsg('m-u1', 'first'), assistantMsg('m-a1', 'final answer', 2)],
    } as never)

    const s = useAiChatStore()
    s.messages[SID] = [
      userMsg('m-u1', 'first'),
      assistantMsg('stream_a1', 'partial', 2),
      userMsg('local_q1', 'queued', { queued: true }),
    ] as never
    s.queuedBySession[SID] = [{ localId: 'local_q1', content: 'queued', paths: [] }]
    s.streaming[SID] = false

    await s._reloadPersisted(SID)

    expect(s.messages[SID].map(m => m.id)).toEqual(['m-u1', 'm-a1', 'local_q1'])
    expect(s.messages[SID][1].content).toEqual([{ type: 'text', text: 'final answer' }])
    expect(s.messages[SID][2].queued).toBe(true)
  })

  it('_mergeHistoryWindow 合并窗口时把排队气泡保留在尾部（不混进更早历史）', async () => {
    vi.mocked(api.getMessages).mockResolvedValue({
      messages: [
        userMsg('m-u3', 'third', { seq: 3 }),
        assistantMsg('m-a3', 'reply', 4),
      ],
    } as never)

    const s = useAiChatStore()
    s.activeSessionId = SID
    s.streaming[SID] = false
    s.streamSid = null
    s.messages[SID] = [
      { id: 'm-u1', role: 'user', content: [{ type: 'text', text: 'older' }], seq: 1 },
      { id: 'local_q1', role: 'user', content: [{ type: 'text', text: 'queued' }], queued: true },
    ] as never
    s.queuedBySession[SID] = [{ localId: 'local_q1', content: 'queued', paths: [] }]

    await s.reloadMessages(SID)

    expect(s.messages[SID].map(m => m.id)).toEqual(['m-u1', 'm-u3', 'm-a3', 'local_q1'])
  })
})

describe('stale runtime-state reconciliation', () => {
  it('对账查询期间开了新回合：过期的 idle 响应不得清掉 streaming', async () => {
    vi.mocked(api.createSession).mockResolvedValue({ id: SID, title: '新会话' } as never)
    vi.mocked(api.getMessages).mockResolvedValue({ messages: [] } as never)
    vi.mocked(api.sendMessage).mockResolvedValue({
      messageId: 'm-u1', model: null, agent: null,
    } as never)
    let resolveRuntime!: (v: any) => void
    vi.mocked(api.getRuntimeState).mockImplementation(
      () => new Promise(res => { resolveRuntime = res }) as never)
    vi.mocked(api.createEventStream).mockReturnValue({ close: vi.fn() } as never)

    const s = useAiChatStore()
    await s.startNewSession()
    // 打开会话后的异步对账还在飞（runtime-state 未返回）
    const syncP = s._syncAfterReconnect(SID)
    // 查询期间用户已发出新回合
    await s.sendUserMessage('new turn during sync')
    expect(s.streaming[SID]).toBe(true)

    // 迟到的旧 idle 响应到达
    resolveRuntime({
      sessionId: SID, sessionStatus: 'active', turnStatus: 'idle',
      opencodeSessionId: 'oc_1', lastMessageId: null, error: null,
    })
    await syncP

    expect(s.streaming[SID]).toBe(true)
    expect(s.messages[SID].some(m => m.id === 'm-u1')).toBe(true)
  })
})
