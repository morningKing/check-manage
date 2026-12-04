/**
 * aiChat store 历史会话归档（2026-12-04）：
 * - loadSessions 把服务端 historical 落进 sessionHistorical；
 * - historicalSessions 只含非置顶的历史标记会话；
 * - groupedSessions 排除历史会话（避免与系统折叠区重复）；
 * - 打开历史会话（服务端刷新 last_active_at）后本地标记立即清除、回到常用列表。
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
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
import { listSessions, getMessages } from '@/api/aiChat'

const SESSIONS = [
  { id: 'sess_recent', title: '近期会话', status: 'active',
    historical: false, pinnedAt: null, groupId: null },
  { id: 'sess_old', title: '旧会话', status: 'active',
    historical: true, pinnedAt: null, groupId: null },
  { id: 'sess_old_pinned', title: '置顶旧会话', status: 'active',
    historical: true, pinnedAt: '2026-12-01T00:00:00', groupId: null },
  { id: 'sess_old_grouped', title: '分组旧会话', status: 'active',
    historical: true, pinnedAt: null, groupId: 'g1' },
]

beforeEach(() => {
  setActivePinia(createPinia())
  vi.clearAllMocks()
  vi.mocked(listSessions).mockResolvedValue({
    sessions: SESSIONS as any,
    groups: [{ id: 'g1', name: '项目A', icon: 'Folder', count: 0 }],
    analysisSessions: [],
  } as any)
})

describe('aiChat store 历史会话归档', () => {
  it('loadSessions 落标记；historicalSessions/groupedSessions 分工正确', async () => {
    const s = useAiChatStore()
    await s.loadSessions()

    expect(s.sessionHistorical).toEqual({
      sess_recent: false,
      sess_old: true,
      sess_old_pinned: true,
      sess_old_grouped: true,
    })
    // 历史区 = 有标记且未置顶（置顶旧会话留在置顶区）
    expect(s.historicalSessions.map(x => x.id))
      .toEqual(['sess_old', 'sess_old_grouped'])
    // 置顶永远不进未分组/分组列表
    expect(s.pinnedSessions.map(x => x.id)).toEqual(['sess_old_pinned'])
    // 未分组列表排除历史会话
    expect(s.groupedSessions(null).map(x => x.id)).toEqual(['sess_recent'])
    // 自定义分组列表同样排除历史会话
    expect(s.groupedSessions('g1')).toEqual([])
  })

  it('置顶历史会话后从历史区消失、回置顶区；取消置顶回历史区', async () => {
    const s = useAiChatStore()
    await s.loadSessions()
    s.sessionPinnedAt.sess_old = '2026-12-04T10:00:00'
    expect(s.historicalSessions.map(x => x.id))
      .toEqual(['sess_old_grouped'])
    expect(s.pinnedSessions.map(x => x.id).sort())
      .toEqual(['sess_old', 'sess_old_pinned'])
    s.sessionPinnedAt.sess_old = null
    expect(s.historicalSessions.map(x => x.id))
      .toEqual(['sess_old', 'sess_old_grouped'])
  })

  it('打开历史会话后标记清除（服务端刷新 last_active_at），回到常用列表', async () => {
    const s = useAiChatStore()
    await s.loadSessions()
    await s.openSession('sess_old', { stream: false })
    expect(s.sessionHistorical.sess_old).toBe(false)
    expect(s.historicalSessions.map(x => x.id)).toEqual(['sess_old_grouped'])
    expect(s.groupedSessions(null).map(x => x.id).sort())
      .toEqual(['sess_old', 'sess_recent'])
    expect(vi.mocked(getMessages)).toHaveBeenCalledWith('sess_old', { limit: 200 })
  })
})
