/**
 * aiChat store 分叉轮询测试（2026-12-01 fork design §2.7）：
 * - POST 起作业 → 每 1s 轮询 → done 后刷新列表并自动打开新会话；
 * - failed 携带服务端 message/code 上抛；
 * - 404（任务行丢失/服务重启）立即失败，不无意义重试；
 * - 同源并发调用共享同一 promise（只起一个作业）。
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { setActivePinia, createPinia } from 'pinia'

vi.mock('@/api/aiChat', () => ({
  createSession: vi.fn(),
  listSessions: vi.fn(async () => ({ sessions: [], groups: [], analysisSessions: [] })),
  getRunningSessions: vi.fn(async () => ({ runningSessionIds: [] })),
  getMessages: vi.fn(async () => ({ messages: [], hasMore: false })),
  listFiles: vi.fn(async () => ({ files: [] })),
  getChanges: vi.fn(async () => ({ changes: [], ok: true })),
  getTurns: vi.fn(async () => ({ turns: [] })),
  getCommands: vi.fn(async () => ({ commands: [] })),
  getPendingQuestion: vi.fn(),
  getPendingPermission: vi.fn(),
  getSessionSkillFit: vi.fn(),
  getRuntimeState: vi.fn(),
  getSessionToolCalls: vi.fn(async () => ({ toolCalls: [] })),
  createEventStream: vi.fn(() => ({ close: vi.fn() })),
  forkSession: vi.fn(),
  getForkJob: vi.fn(),
  renameSession: vi.fn(),
  deleteSession: vi.fn(),
  clearSession: vi.fn(),
  uploadFile: vi.fn(),
  searchFiles: vi.fn(),
  uploadSkill: vi.fn(),
  setMessageFeedback: vi.fn(),
  sendMessage: vi.fn(),
  setPermissionMode: vi.fn(),
  undoToMessage: vi.fn(),
  redoSession: vi.fn(),
  compactSession: vi.fn(),
  abortSession: vi.fn(),
  postCommand: vi.fn(),
  getMcpServices: vi.fn(),
  getSubtaskMessages: vi.fn(),
  getLspFormatter: vi.fn(),
  replyQuestion: vi.fn(),
  rejectQuestion: vi.fn(),
  replyPermission: vi.fn(),
  createSessionGroup: vi.fn(),
  renameSessionGroup: vi.fn(),
  deleteSessionGroup: vi.fn(),
  moveSessionToGroup: vi.fn(),
  pinSession: vi.fn(),
  closeSession: vi.fn(),
  reopenSession: vi.fn(),
}))

import { useAiChatStore } from '../aiChat'
import { forkSession as apiForkSession, getForkJob } from '@/api/aiChat'

beforeEach(() => {
  setActivePinia(createPinia())
  vi.clearAllMocks()
  vi.useFakeTimers()
})

/** 先冲刷 POST 的 microtask（挂起 1s 轮询计时器），再推进一个轮询周期。 */
async function tick(ms = 1000) {
  await vi.advanceTimersByTimeAsync(0)
  await vi.advanceTimersByTimeAsync(ms)
}

afterEach(() => {
  vi.useRealTimers()
})

describe('aiChat store fork', () => {
  it('轮询到 done：清进度态、刷新列表并自动打开新会话', async () => {
    const s = useAiChatStore()
    const loadSpy = vi.spyOn(s, 'loadSessions').mockResolvedValue()
    const openSpy = vi.spyOn(s, 'openSession').mockResolvedValue()
    vi.mocked(apiForkSession).mockResolvedValueOnce({
      jobId: 'fork_1', status: 'running', phase: 'copying' })
    vi.mocked(getForkJob)
      .mockResolvedValueOnce({ jobId: 'fork_1', status: 'running', phase: 'forking' } as any)
      .mockResolvedValueOnce({
        jobId: 'fork_1', status: 'done', phase: 'finalizing', mode: 'native',
        newSessionId: 'sess_new', title: '源会话（分叉）' } as any)

    const p = s.forkSession('s1', 'msg_a1')
    await vi.advanceTimersByTimeAsync(0)      // 冲刷 POST microtask
    expect(s.forkJobs['s1']).toEqual(
      { jobId: 'fork_1', status: 'running', phase: 'copying' })
    await tick()                              // 第一次轮询：running
    expect(s.forkJobs['s1']?.phase).toBe('forking')
    await tick()                              // 第二次轮询：done
    const res = await p

    expect(res).toEqual({ sessionId: 'sess_new', title: '源会话（分叉）', mode: 'native' })
    expect(s.forkJobs['s1']).toBeUndefined()
    expect(loadSpy).toHaveBeenCalledTimes(1)
    expect(openSpy).toHaveBeenCalledWith('sess_new')
  })

  it('failed：上抛服务端 message 与 code，并清进度态', async () => {
    const s = useAiChatStore()
    vi.mocked(apiForkSession).mockResolvedValueOnce({
      jobId: 'fork_2', status: 'running', phase: 'copying' })
    vi.mocked(getForkJob).mockResolvedValueOnce({
      jobId: 'fork_2', status: 'failed',
      error: { code: 'FORK_WORKSPACE_TOO_LARGE', message: '工作区 9000MB 超过上限 2048MB' },
    } as any)
    const p = s.forkSession('s2', 'msg_a1')
    const assertion = expect(p).rejects.toMatchObject({
      message: '工作区 9000MB 超过上限 2048MB',
      code: 'FORK_WORKSPACE_TOO_LARGE',
    })
    await tick()
    await assertion
    expect(s.forkJobs['s2']).toBeUndefined()
  })

  it('404（任务丢失/服务重启）立即失败不重试', async () => {
    const s = useAiChatStore()
    vi.mocked(apiForkSession).mockResolvedValueOnce({
      jobId: 'fork_3', status: 'running', phase: 'copying' })
    vi.mocked(getForkJob).mockRejectedValueOnce({ response: { status: 404 } })
    const p = s.forkSession('s3', 'msg_a1')
    const assertion = expect(p).rejects.toThrow('分叉任务状态丢失')
    await tick()
    await assertion
    expect(getForkJob).toHaveBeenCalledTimes(1)
    expect(s.forkJobs['s3']).toBeUndefined()
  })

  it('同源并发调用共享同一 promise（只起一个作业）', async () => {
    const s = useAiChatStore()
    const loadSpy = vi.spyOn(s, 'loadSessions').mockResolvedValue()
    const openSpy = vi.spyOn(s, 'openSession').mockResolvedValue()
    vi.mocked(apiForkSession).mockResolvedValueOnce({
      jobId: 'fork_4', status: 'running', phase: 'copying' })
    vi.mocked(getForkJob).mockResolvedValueOnce({
      jobId: 'fork_4', status: 'done', newSessionId: 'sess_n4' } as any)
    const p1 = s.forkSession('s4', 'msg_a1')
    const p2 = s.forkSession('s4', 'msg_a1')
    await tick()
    await Promise.all([p1, p2])
    expect(apiForkSession).toHaveBeenCalledTimes(1)
    expect(loadSpy).toHaveBeenCalledTimes(1)
    expect(openSpy).toHaveBeenCalledWith('sess_n4')
  })
})
