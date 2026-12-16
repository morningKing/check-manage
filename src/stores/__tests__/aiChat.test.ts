/**
 * aiChat store tests.
 */

import { describe, it, expect, beforeEach, vi } from 'vitest'
import { setActivePinia, createPinia } from 'pinia'

vi.mock('@/api/aiChat', () => ({
  createSession: vi.fn(),
  listSessions: vi.fn(),
  getRunningSessions: vi.fn(),
  renameSession: vi.fn(),
  deleteSession: vi.fn(),
  clearSession: vi.fn(),
  getMessages: vi.fn(),
  getTurns: vi.fn(async () => ({ turns: [] })),
  getRuntimeState: vi.fn(),
  getPendingQuestion: vi.fn(async () => ({ data: null })),
  sendMessage: vi.fn(),
  setMessageFeedback: vi.fn(),
  uploadFile: vi.fn(),
  listFiles: vi.fn(() => Promise.resolve({ files: [] })),
  searchFiles: vi.fn(() => Promise.resolve({ files: [], truncated: false })),
  getChanges: vi.fn(),
  setPermissionMode: vi.fn(),
  getPendingPermission: vi.fn(),
  createEventStream: vi.fn(() => ({ close: vi.fn() })),
}))

import { useAiChatStore } from '../aiChat'
import * as api from '@/api/aiChat'

beforeEach(() => {
  setActivePinia(createPinia())
  vi.clearAllMocks()
})

describe('useAiChatStore', () => {
  it('createSession populates activeSession and opens stream', async () => {
    vi.mocked(api.createSession).mockResolvedValue({
      id: 'sess_1', title: '新会话', workspacePath: '/ws',
    })
    vi.mocked(api.getMessages).mockResolvedValue({ messages: [] })

    const store = useAiChatStore()
    await store.startNewSession()

    expect(store.activeSessionId).toBe('sess_1')
    expect(api.createEventStream).toHaveBeenCalledWith('sess_1', expect.any(Object))
  })

  it('message.part.updated replaces the part text snapshot (assistant only)', async () => {
    vi.mocked(api.createSession).mockResolvedValue({
      id: 'sess_1', title: '新会话', workspacePath: '/ws',
    })
    vi.mocked(api.getMessages).mockResolvedValue({ messages: [] })

    let handlers: any
    vi.mocked(api.createEventStream).mockImplementation((_id, h) => {
      handlers = h
      return { close: vi.fn() }
    })

    const store = useAiChatStore()
    await store.startNewSession()

    // assistant message announced, then its text part streams as full snapshots
    handlers.onEvent({ event: 'message.updated', data: { info: { id: 'm1', role: 'assistant' } } })
    handlers.onEvent({ event: 'message.part.updated', data: { part: { id: 'p1', type: 'text', messageID: 'm1', text: 'he' } } })
    handlers.onEvent({ event: 'message.part.updated', data: { part: { id: 'p1', type: 'text', messageID: 'm1', text: 'hello' } } })

    const msgs = store.messages['sess_1']
    expect(msgs).toHaveLength(1)
    expect(msgs[0].role).toBe('assistant')
    // snapshot semantics: replaced, not appended → "hello", not "hehello"
    expect(msgs[0].content).toHaveLength(1)
    expect((msgs[0].content[0] as any).text).toBe('hello')
  })

  it('ignores parts that do not belong to an assistant message (e.g. user echo)', async () => {
    vi.mocked(api.createSession).mockResolvedValue({
      id: 'sess_1', title: '新会话', workspacePath: '/ws',
    })
    vi.mocked(api.getMessages).mockResolvedValue({ messages: [] })
    let handlers: any
    vi.mocked(api.createEventStream).mockImplementation((_id, h) => { handlers = h; return { close: vi.fn() } })

    const store = useAiChatStore()
    await store.startNewSession()
    // user message part (messageID never registered as assistant) must not render
    handlers.onEvent({ event: 'message.part.updated', data: { part: { id: 'pu', type: 'text', messageID: 'muser', text: 'echo' } } })
    expect(store.messages['sess_1']).toHaveLength(0)
  })

  it('session.idle flips streaming flag off', async () => {
    vi.mocked(api.createSession).mockResolvedValue({
      id: 'sess_1', title: '新会话', workspacePath: '/ws',
    })
    vi.mocked(api.getMessages).mockResolvedValue({ messages: [] })

    let handlers: any
    vi.mocked(api.createEventStream).mockImplementation((_id, h) => {
      handlers = h
      return { close: vi.fn() }
    })

    const store = useAiChatStore()
    await store.startNewSession()
    handlers.onEvent({ event: 'message.updated', data: { info: { id: 'm1', role: 'assistant' } } })
    handlers.onEvent({ event: 'message.part.updated', data: { part: { id: 'p1', type: 'text', messageID: 'm1', text: 'hi' } } })
    handlers.onEvent({ event: 'session.idle', data: { sessionID: 'oc' } })

    expect(store.streaming['sess_1']).toBe(false)
  })

  it('sendUserMessage pushes a user msg then calls API', async () => {
    vi.mocked(api.createSession).mockResolvedValue({
      id: 'sess_1', title: '新会话', workspacePath: '/ws',
    })
    vi.mocked(api.getMessages).mockResolvedValue({ messages: [] })
    vi.mocked(api.sendMessage).mockResolvedValue({ messageId: 'msg_1', model: null })

    const store = useAiChatStore()
    await store.startNewSession()
    await store.sendUserMessage('how are you')

    expect(store.messages['sess_1'][0].role).toBe('user')
    // args: sessionId, content, attachments, model, agent, agentMentions, variant
    expect(api.sendMessage).toHaveBeenCalledWith('sess_1', 'how are you', [], '', '', [], '')
    expect(store.streaming['sess_1']).toBe(true)
  })

  it('send during an in-flight startNewSession lands in the NEW session', async () => {
    vi.mocked(api.getMessages).mockResolvedValue({ messages: [] })
    vi.mocked(api.sendMessage).mockResolvedValue({ messageId: 'msg_1', model: null })
    let release: (v: any) => void = () => {}
    vi.mocked(api.createSession).mockReturnValueOnce(new Promise<any>(res => { release = res }))

    const store = useAiChatStore()
    store.activeSessionId = 'old_session'
    store.messages['old_session'] = []

    const creating = store.startNewSession()
    const sending = store.sendUserMessage('hi')
    // send is parked until creation resolves, then targets the new session
    expect(api.sendMessage).not.toHaveBeenCalled()
    release({ id: 'sess_new', title: '新会话', workspacePath: '/ws' })
    await creating
    await sending
    expect(api.sendMessage).toHaveBeenCalledWith('sess_new', 'hi', [], '', '', [], '')
    expect(store.messages['sess_new'][0].role).toBe('user')
    expect(store.messages['old_session']).toEqual([])
  })

  it('concurrent startNewSession calls share one createSession request', async () => {
    vi.mocked(api.getMessages).mockResolvedValue({ messages: [] })
    let release: (v: any) => void = () => {}
    vi.mocked(api.createSession).mockReturnValueOnce(new Promise<any>(res => { release = res }))

    const store = useAiChatStore()
    const p1 = store.startNewSession()
    const p2 = store.startNewSession()   // 新建会话 + send 自动建会话并发
    expect(api.createSession).toHaveBeenCalledTimes(1)
    release({ id: 'sess_new', title: '新会话', workspacePath: '/ws' })
    await expect(Promise.all([p1, p2])).resolves.toEqual(['sess_new', 'sess_new'])
    expect(api.createSession).toHaveBeenCalledTimes(1)
  })

  it('captures tool-use parts (MCP/built-in tool calls) on the assistant message', async () => {
    vi.mocked(api.createSession).mockResolvedValue({ id: 'sess_1', title: '新会话', workspacePath: '/ws' })
    vi.mocked(api.getMessages).mockResolvedValue({ messages: [] })
    let handlers: any
    vi.mocked(api.createEventStream).mockImplementation((_id, h) => { handlers = h; return { close: vi.fn() } })

    const store = useAiChatStore()
    await store.startNewSession()
    handlers.onEvent({ event: 'message.updated', data: { info: { id: 'm1', role: 'assistant' } } })
    handlers.onEvent({ event: 'message.part.updated', data: { part: {
      id: 'tp', type: 'tool', messageID: 'm1', tool: 'list_collections',
      state: { status: 'completed', title: 'list', input: { x: 1 }, output: 'ok' },
    } } })

    const parts = store.messages['sess_1'][0].content
    const tool = parts.find((p: any) => p.type === 'tool_use') as any
    expect(tool).toBeTruthy()
    expect(tool.name).toBe('list_collections')
    expect(tool.status).toBe('completed')
    expect(tool.result).toBe('ok')
  })

  it('renders task tool delegation as a subtask_use bubble (natural-language path)', async () => {
    vi.mocked(api.createSession).mockResolvedValue({ id: 'sess_1', title: '新会话', workspacePath: '/ws' })
    vi.mocked(api.getMessages).mockResolvedValue({ messages: [] })
    let handlers: any
    vi.mocked(api.createEventStream).mockImplementation((_id, h) => { handlers = h; return { close: vi.fn() } })

    const store = useAiChatStore()
    await store.startNewSession()
    handlers.onEvent({ event: 'message.updated', data: { info: { id: 'm1', role: 'assistant' } } })
    handlers.onEvent({ event: 'message.part.updated', data: { part: {
      id: 'tp', type: 'tool', messageID: 'm1', tool: 'task',
      state: { status: 'running',
               input: { subagent_type: 'general', description: 'count lines' },
               metadata: { sessionId: 'ses_child' } },
    } } })

    const parts = store.messages['sess_1'][0].content
    expect(parts).toHaveLength(1)
    expect(parts[0]).toMatchObject({ type: 'subtask_use', subtaskId: 'ses_child',
                                     agent: 'general', description: 'count lines',
                                     status: 'running' })
  })

  it('dedupes subtask part + task tool part into one bubble with the child id', async () => {
    vi.mocked(api.createSession).mockResolvedValue({ id: 'sess_1', title: '新会话', workspacePath: '/ws' })
    vi.mocked(api.getMessages).mockResolvedValue({ messages: [] })
    let handlers: any
    vi.mocked(api.createEventStream).mockImplementation((_id, h) => { handlers = h; return { close: vi.fn() } })

    const store = useAiChatStore()
    await store.startNewSession()
    handlers.onEvent({ event: 'message.updated', data: { info: { id: 'm1', role: 'assistant' } } })
    // subtask part 先到——sessionID 是父会话，暂时只能用
    handlers.onEvent({ event: 'message.part.updated', data: { part: {
      id: 'sp', type: 'subtask', messageID: 'm1', sessionID: 'sess_parent_oc',
      agent: 'build', description: 'review changes',
    } } })
    // tool:'task' 后到——带上真实子会话 id，回补到已有气泡上，不新增气泡
    handlers.onEvent({ event: 'message.part.updated', data: { part: {
      id: 'tp', type: 'tool', messageID: 'm1', tool: 'task',
      state: { status: 'running', metadata: { sessionId: 'ses_child_real' } },
    } } })

    const parts = store.messages['sess_1'][0].content
    const stubs = parts.filter((p: any) => p.type === 'subtask_use') as any[]
    expect(stubs).toHaveLength(1)
    expect(stubs[0].subtaskId).toBe('ses_child_real')
    expect(stubs[0].agent).toBe('build')
    expect(stubs[0].description).toBe('review changes')
  })

  it('accumulates reasoning text and toggles thinking', async () => {
    vi.mocked(api.createSession).mockResolvedValue({ id: 'sess_1', title: '新会话', workspacePath: '/ws' })
    vi.mocked(api.getMessages).mockResolvedValue({ messages: [] })
    let handlers: any
    vi.mocked(api.createEventStream).mockImplementation((_id, h) => { handlers = h; return { close: vi.fn() } })

    const store = useAiChatStore()
    await store.startNewSession()
    handlers.onEvent({ event: 'message.updated', data: { info: { id: 'm1', role: 'assistant' } } })
    handlers.onEvent({ event: 'message.part.updated', data: { part: { id: 'r1', type: 'reasoning', messageID: 'm1', text: '思考中…' } } })
    expect(store.reasoning['sess_1']).toBe('思考中…')
    expect(store.thinking['sess_1']).toBe(true)

    handlers.onEvent({ event: 'session.idle', data: { sessionID: 'oc' } })
    expect(store.thinking['sess_1']).toBe(false)
  })

  it('拼接多个 reasoning part 的文本时不插入换行（OpenCode 把一段推理拆成多个短 part）', async () => {
    vi.mocked(api.createSession).mockResolvedValue({ id: 'sess_1', title: '新会话', workspacePath: '/ws' })
    vi.mocked(api.getMessages).mockResolvedValue({ messages: [] })
    let handlers: any
    vi.mocked(api.createEventStream).mockImplementation((_id, h) => { handlers = h; return { close: vi.fn() } })

    const store = useAiChatStore()
    await store.startNewSession()
    handlers.onEvent({ event: 'message.updated', data: { info: { id: 'm1', role: 'assistant' } } })
    handlers.onEvent({ event: 'message.part.updated', data: { part: { id: 'r1', type: 'reasoning', messageID: 'm1', text: '我' } } })
    handlers.onEvent({ event: 'message.part.updated', data: { part: { id: 'r2', type: 'reasoning', messageID: 'm1', text: '在' } } })
    handlers.onEvent({ event: 'message.part.updated', data: { part: { id: 'r3', type: 'reasoning', messageID: 'm1', text: '想' } } })
    expect(store.reasoning['sess_1']).toBe('我在想')
  })

  it('loadChanges populates changes for the session', async () => {
    const store = useAiChatStore()
    ;(api.getChanges as any).mockResolvedValue({
      changes: [{ path: 'repo/new.txt', status: 'added' }], truncated: false,
    })
    store.activeSessionId = 's1'
    await store.loadChanges('s1')
    expect(store.changes['s1']).toEqual([{ path: 'repo/new.txt', status: 'added' }])
    expect(store.activeChanges).toEqual([{ path: 'repo/new.txt', status: 'added' }])
  })

  it('surfaces outputs/ and workspace-root generated files, and lists uploads/ separately, after session.idle', async () => {
    vi.mocked(api.createSession).mockResolvedValue({ id: 'sess_1', title: '新会话', workspacePath: '/ws' })
    vi.mocked(api.getMessages).mockResolvedValue({ messages: [] })
    let handlers: any
    vi.mocked(api.createEventStream).mockImplementation((_id, h) => { handlers = h; return { close: vi.fn() } })
    vi.mocked(api.listFiles).mockResolvedValue({ files: [
      { name: 'out.py', path: 'outputs/out.py', dir: 'outputs', size: 12 },
      { name: 'report.md', path: 'report.md', dir: 'workspace', size: 6 },
      { name: 'in.txt', path: 'uploads/in.txt', dir: 'uploads', size: 5 },
    ] })

    const store = useAiChatStore()
    await store.startNewSession()
    handlers.onEvent({ event: 'session.idle', data: { sessionID: 'oc' } })
    await Promise.resolve(); await Promise.resolve()  // let loadFiles promise settle

    // generated artifacts (outputs/ + workspace root) surface in outputs…
    expect(store.outputs['sess_1'].map(f => f.name)).toEqual(['out.py', 'report.md'])
    // …and user uploads surface in their own group (so the file drawer shows them)
    expect(store.uploads['sess_1'].map(f => f.name)).toEqual(['in.txt'])
  })

  it('uploadAttachment refreshes the file list so the new upload shows immediately', async () => {
    vi.mocked(api.createSession).mockResolvedValue({ id: 'sess_1', title: '新会话', workspacePath: '/ws' })
    vi.mocked(api.getMessages).mockResolvedValue({ messages: [] })
    vi.mocked(api.createEventStream).mockImplementation((_id, h) => { void h; return { close: vi.fn() } })
    vi.mocked(api.uploadFile).mockResolvedValue({ name: 'data.csv', path: 'uploads/data.csv', size: 7 })
    vi.mocked(api.listFiles).mockResolvedValue({ files: [] })

    const store = useAiChatStore()
    await store.startNewSession()
    const listCallsBefore = vi.mocked(api.listFiles).mock.calls.length

    // After the upload, the refresh returns the freshly uploaded file.
    vi.mocked(api.listFiles).mockResolvedValue({
      files: [{ name: 'data.csv', path: 'uploads/data.csv', dir: 'uploads', size: 7 }],
    })
    await store.uploadAttachment(new File(['x'], 'data.csv'))

    // attachment chip added AND file list re-fetched so the drawer shows the upload
    expect(api.uploadFile).toHaveBeenCalledWith('sess_1', expect.any(File))
    expect(vi.mocked(api.listFiles).mock.calls.length).toBeGreaterThan(listCallsBefore)
    expect(store.uploads['sess_1'].map(f => f.name)).toEqual(['data.csv'])
  })

  // ---- @ 联想服务端搜索（含克隆仓库文件）：mentionSearch 状态与动作 ----

  it('searchMentionFiles stores server results keyed by query', async () => {
    vi.mocked(api.searchFiles).mockResolvedValue({ files: [
      { name: 'alpha.py', path: 'repo/src/alpha.py', dir: 'workspace', size: 3 },
    ], truncated: false })

    const store = useAiChatStore()
    await store.searchMentionFiles('sess_1', 'alpha')

    expect(api.searchFiles).toHaveBeenCalledWith('sess_1', 'alpha')
    expect(store.mentionSearch['sess_1']).toEqual({
      query: 'alpha',
      files: [{ name: 'alpha.py', path: 'repo/src/alpha.py', dir: 'workspace', size: 3 }],
    })
  })

  it('searchMentionFiles drops a stale response whose query is no longer the latest', async () => {
    let resolveFirst!: (v: Awaited<ReturnType<typeof api.searchFiles>>) => void
    vi.mocked(api.searchFiles)
      .mockImplementationOnce(() => new Promise(r => { resolveFirst = r }))
      .mockResolvedValueOnce({ files: [
        { name: 'alpha.py', path: 'repo/src/alpha.py', dir: 'workspace', size: 3 },
      ], truncated: false })

    const store = useAiChatStore()
    const stale = store.searchMentionFiles('sess_1', 'alp')
    await store.searchMentionFiles('sess_1', 'alpha')   // 新查询后发先至
    resolveFirst({ files: [{ name: 'x', path: 'x.py', dir: 'workspace', size: 1 }], truncated: false })
    await stale; await Promise.resolve()

    // 过期响应不落地——palette 只吃最新 query 的结果
    expect(store.mentionSearch['sess_1']?.query).toBe('alpha')
  })

  it('searchMentionFiles failures are non-fatal (local filter fallback stays)', async () => {
    vi.mocked(api.searchFiles).mockRejectedValue(new Error('boom'))
    const store = useAiChatStore()
    await expect(store.searchMentionFiles('sess_1', 'alpha')).resolves.toBeUndefined()
    expect(store.mentionSearch['sess_1']).toBeUndefined()
  })

  it('ensureMentionFile records searched files into mentionChips only (drawer\'s outputs untouched)', () => {
    const store = useAiChatStore()
    const f = { name: 'alpha.py', path: 'repo/src/alpha.py', dir: 'workspace' as const, size: 3 }
    store.ensureMentionFile('sess_1', f)
    store.ensureMentionFile('sess_1', { ...f })   // 按路径去重
    expect(store.mentionChips['sess_1']).toEqual([f])
    // 关键契约：outputs 是文件抽屉产出分组的数据源，绝不能被 @ 采纳混入
    expect(store.outputs['sess_1']).toBeUndefined()
  })

  it('ensureMentionFile skips files already present in uploads/outputs lists', () => {
    const store = useAiChatStore()
    store.uploads['sess_1'] = [{ name: 'in.txt', path: 'uploads/in.txt', dir: 'uploads', size: 1 }]
    store.outputs['sess_1'] = [{ name: 'out.md', path: 'outputs/out.md', dir: 'outputs', size: 2 }]
    store.ensureMentionFile('sess_1', { name: 'in.txt', path: 'uploads/in.txt', dir: 'uploads', size: 1 })
    store.ensureMentionFile('sess_1', { name: 'out.md', path: 'outputs/out.md', dir: 'outputs', size: 2 })
    expect(store.mentionChips['sess_1']).toEqual([])
  })

  it('clearSession wipes mentionChips and mentionSearch with the rest of per-session state', async () => {
    vi.mocked(api.createSession).mockResolvedValue({ id: 'sess_1', title: '新会话', workspacePath: '/ws' })
    vi.mocked(api.getMessages).mockResolvedValue({ messages: [] })
    vi.mocked(api.createEventStream).mockImplementation((_id, h) => { void h; return { close: vi.fn() } })
    ;(api.clearSession as any).mockResolvedValue({ ok: true, status: 'active' })
    vi.mocked(api.listFiles).mockResolvedValue({ files: [] })

    const store = useAiChatStore()
    await store.startNewSession()
    store.ensureMentionFile('sess_1', { name: 'a.py', path: 'repo/a.py', dir: 'workspace', size: 1 })
    store.mentionSearch['sess_1'] = { query: 'a', files: [] }

    await store.clearSession('sess_1')
    expect(store.mentionChips['sess_1']).toEqual([])
    expect(store.mentionSearch['sess_1']).toBeNull()
  })

  it('clearSession wipes local history/files, keeps the session active, and reopens the stream', async () => {
    vi.mocked(api.createSession).mockResolvedValue({ id: 'sess_1', title: '新会话', workspacePath: '/ws' })
    vi.mocked(api.getMessages).mockResolvedValue({ messages: [] })
    vi.mocked(api.createEventStream).mockImplementation((_id, h) => { void h; return { close: vi.fn() } })
    ;(api.clearSession as any).mockResolvedValue({ ok: true, status: 'active' })

    const store = useAiChatStore()
    await store.startNewSession()
    // seed local per-session state that clear must reset
    store.messages['sess_1'] = [{ id: 'm1', role: 'user', content: [{ type: 'text', text: 'hi' }] }]
    store.outputs['sess_1'] = [{ name: 'a.txt', path: 'a.txt', dir: 'workspace', size: 1 }]
    store.changes['sess_1'] = [{ path: 'a.txt', status: 'added' }]
    const streamCallsBefore = vi.mocked(api.createEventStream).mock.calls.length

    await store.clearSession('sess_1')

    expect(api.clearSession).toHaveBeenCalledWith('sess_1')
    expect(store.messages['sess_1']).toEqual([])
    expect(store.outputs['sess_1']).toEqual([])
    expect(store.changes['sess_1']).toEqual([])
    expect(store.sessions.find(s => s.id === 'sess_1')?.status).toBe('active')
    // active session reconnects to the fresh OpenCode context
    expect(vi.mocked(api.createEventStream).mock.calls.length).toBe(streamCallsBefore + 1)
  })
})

describe('runningSessions（侧边栏「执行中」指示）', () => {
  it('isSessionRunning 取本页 streaming 与服务端轮询集合的并集', async () => {
    vi.mocked(api.getRunningSessions).mockResolvedValue({ runningSessionIds: ['sess_srv'] })
    const store = useAiChatStore()
    expect(store.isSessionRunning('sess_srv')).toBe(false)
    await store.refreshRunningSessions()
    expect(store.isSessionRunning('sess_srv')).toBe(true)
    // 本标签页正在流式输出的回合无需等服务端轮询
    store.streaming['sess_local'] = true
    expect(store.isSessionRunning('sess_local')).toBe(true)
    expect(store.isSessionRunning('sess_none')).toBe(false)
  })

  it('refreshRunningSessions 整体替换：已结束的回合随下一轮轮询收敛', async () => {
    vi.mocked(api.getRunningSessions)
      .mockResolvedValueOnce({ runningSessionIds: ['sess_a', 'sess_b'] })
      .mockResolvedValue({ runningSessionIds: ['sess_a'] })
    const store = useAiChatStore()
    await store.refreshRunningSessions()
    expect(store.isSessionRunning('sess_b')).toBe(true)
    await store.refreshRunningSessions()
    expect(store.isSessionRunning('sess_b')).toBe(false)
    expect(store.isSessionRunning('sess_a')).toBe(true)
  })

  it('轮询失败静默保留旧集合', async () => {
    vi.mocked(api.getRunningSessions)
      .mockResolvedValueOnce({ runningSessionIds: ['sess_a'] })
      .mockRejectedValueOnce(new Error('network down'))
    const store = useAiChatStore()
    await store.refreshRunningSessions()
    await store.refreshRunningSessions()
    expect(store.isSessionRunning('sess_a')).toBe(true)
  })
})

describe('setFeedback（消息点赞/点踩）', () => {
  it('setFeedback 乐观更新 + 失败回滚', async () => {
    const store = useAiChatStore()
    store.messages['sess_1'] = [
      { id: 'm1', role: 'assistant', content: [{ type: 'text', text: 'hi' }] },
    ]
    vi.mocked(api.setMessageFeedback).mockRejectedValueOnce(new Error('net'))

    await expect(store.setFeedback('sess_1', 'm1', 1)).rejects.toThrow('net')
    expect(store.messages['sess_1'][0].rating).toBeNull()   // 回滚

    vi.mocked(api.setMessageFeedback).mockResolvedValueOnce({ messageId: 'm1', rating: 1 })
    await store.setFeedback('sess_1', 'm1', 1)
    expect(store.messages['sess_1'][0].rating).toBe(1)

    await store.setFeedback('sess_1', 'm1', 0)
    expect(store.messages['sess_1'][0].rating).toBeNull()
  })
})

describe('permissionMode（bypass）', () => {
  it('setPermissionMode 乐观更新、bypass 清卡、失败回滚', async () => {
    const store = useAiChatStore()
    store.sessions = [{ id: 'sess_1', title: 'T', permissionMode: 'ask' }]
    store.pendingPermissions['sess_1'] = [{ id: 'r1' } as never]

    vi.mocked(api.setPermissionMode).mockRejectedValueOnce(new Error('net'))
    await expect(store.setPermissionMode('sess_1', 'bypass')).rejects.toThrow('net')
    expect(store.sessions[0].permissionMode).toBe('ask')     // 回滚

    vi.mocked(api.setPermissionMode).mockResolvedValueOnce({ sessionId: 'sess_1', mode: 'bypass' })
    await store.setPermissionMode('sess_1', 'bypass')
    expect(store.sessions[0].permissionMode).toBe('bypass')
    expect(store.pendingPermissions['sess_1']).toEqual([])   // 翻转清卡
  })

  it('setPermissionMode 失败回滚模式并触发 pending 对账', async () => {
    const store = useAiChatStore()
    store.sessions = [{ id: 'sess_1', title: 'T', permissionMode: 'ask' }]
    store.pendingPermissions['sess_1'] = []
    // loadPendingPermission 是 store action 而非 api 函数（计划稿的
    // api.loadPendingPermission 断言不适用）——按计划备选改 spy store action，
    // 并加验底层 api.getPendingPermission 确实按 sid 发起了对账请求。
    const reconcile = vi.spyOn(store, 'loadPendingPermission')
    vi.mocked(api.setPermissionMode).mockRejectedValueOnce(new Error('net'))
    await expect(store.setPermissionMode('sess_1', 'bypass')).rejects.toThrow('net')
    expect(store.sessions[0].permissionMode).toBe('ask')
    expect(reconcile).toHaveBeenCalledWith('sess_1')
    expect(api.getPendingPermission).toHaveBeenCalledWith('sess_1')
  })

  it('bypass 会话的 permission.asked 进 autoApproved，不进 pendingPermissions', () => {
    const store = useAiChatStore()
    store.sessions = [{ id: 'sess_1', title: 'T', permissionMode: 'bypass' }]
    store._handleEvent('sess_1', 'permission.asked', {
      id: 'r9', sessionID: 'oc1', permission: 'external_directory',
    } as never)
    expect(store.pendingPermissions['sess_1'] ?? []).toEqual([])
    // chip 元素带请求 id：SSE 爆发/重连重放同一询问时按 id 去重，不重复堆 chip
    expect(store.autoApproved['sess_1']).toEqual([
      { id: 'r9', permission: 'external_directory', at: expect.any(Number) },
    ])
  })

  it('ask 会话的 permission.asked 仍进 pendingPermissions', () => {
    const store = useAiChatStore()
    store.sessions = [{ id: 'sess_1', title: 'T', permissionMode: 'ask' }]
    store._handleEvent('sess_1', 'permission.asked', {
      id: 'r9', sessionID: 'oc1', permission: 'external_directory',
    } as never)
    expect(store.pendingPermissions['sess_1']).toHaveLength(1)
    expect(store.autoApproved['sess_1']).toBeUndefined()
  })

  describe('_syncAfterReconnect 指纹判据（打开会话去重复拉取）', () => {
    const threeMessages = [
      { id: 'm1', role: 'user', content: [{ type: 'text', text: 'a' }], createdAt: '', seq: 1 },
      { id: 'm2', role: 'assistant', content: [{ type: 'text', text: 'b' }], createdAt: '', seq: 2 },
      { id: 'm3', role: 'assistant', content: [{ type: 'text', text: 'c' }], createdAt: '', seq: 3 },
    ] as never[]

    function seedAdopted(store: ReturnType<typeof useAiChatStore>, messages: never[]) {
      store.activeSessionId = 'sess_1'
      store._adoptHistory('sess_1', { messages, hasMore: false, revert: null } as never)
    }

    it('内存窗口已覆盖服务端最新消息 → 不再整替（打开 idle 会话只拉一次）', async () => {
      vi.mocked(api.getMessages).mockResolvedValue({
        messages: threeMessages, hasMore: false, revert: null,
      } as never)
      vi.mocked(api.getRuntimeState).mockResolvedValue({
        sessionId: 'sess_1', sessionStatus: 'active', turnStatus: 'idle',
        opencodeSessionId: null, lastMessageId: 'm3', error: null,
      } as never)
      const store = useAiChatStore()
      seedAdopted(store, threeMessages)
      // openSession 后 _syncAfterReconnect 对 idle 会话还会调 _reloadPersisted——
      // 窗口指纹（最新消息 id）一致就必须让位，否则打开即两次 200 条整替
      // （两次全量重渲染，重度会话卡顿大头之一）。
      await store._syncAfterReconnect('sess_1')
      expect(api.getMessages).not.toHaveBeenCalled()
      expect(store.messages['sess_1']).toHaveLength(3)
    })

    it('服务端有更新（拉取后、订阅前恰好落库）→ 指纹不一致，照旧收敛整替', async () => {
      vi.mocked(api.getMessages).mockResolvedValue({
        messages: threeMessages, hasMore: false, revert: null,
      } as never)
      vi.mocked(api.getRuntimeState).mockResolvedValue({
        sessionId: 'sess_1', sessionStatus: 'active', turnStatus: 'idle',
        opencodeSessionId: null, lastMessageId: 'm_new', error: null,
      } as never)
      const store = useAiChatStore()
      seedAdopted(store, threeMessages)
      await store._syncAfterReconnect('sess_1')
      expect(api.getMessages).toHaveBeenCalledTimes(1)
      expect(store.messages['sess_1']).toHaveLength(3)
    })

    it('两侧皆空（空会话）→ 跳过整替', async () => {
      vi.mocked(api.getMessages).mockResolvedValue({
        messages: [], hasMore: false, revert: null,
      } as never)
      vi.mocked(api.getRuntimeState).mockResolvedValue({
        sessionId: 'sess_1', sessionStatus: 'active', turnStatus: 'idle',
        opencodeSessionId: null, lastMessageId: null, error: null,
      } as never)
      const store = useAiChatStore()
      seedAdopted(store, [])
      await store._syncAfterReconnect('sess_1')
      expect(api.getMessages).not.toHaveBeenCalled()
    })
  })
})
