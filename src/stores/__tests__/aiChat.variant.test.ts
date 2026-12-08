import { describe, it, expect, beforeEach, vi } from 'vitest'
import { setActivePinia, createPinia } from 'pinia'

vi.mock('@/api/aiChat', () => ({
  sendMessage: vi.fn().mockResolvedValue({ messageId: 'm1', model: null, agent: null }),
  createSession: vi.fn(),
  listSessions: vi.fn().mockResolvedValue({ sessions: [] }),
  renameSession: vi.fn(),
  deleteSession: vi.fn(),
  getMessages: vi.fn().mockResolvedValue({ messages: [] }),
  getTurns: vi.fn(async () => ({ turns: [] })),
  uploadFile: vi.fn(),
  uploadSkill: vi.fn(),
  listFiles: vi.fn().mockResolvedValue({ files: [] }),
  getChanges: vi.fn().mockResolvedValue({ changes: [], ok: true }),
  getMcpServices: vi.fn().mockResolvedValue({ servers: [] }),
  getCommands: vi.fn().mockResolvedValue({ commands: [], skills: [] }),
  postCommand: vi.fn(),
  abortSession: vi.fn(),
  undoToMessage: vi.fn(),
  redoSession: vi.fn(),
  createEventStream: vi.fn().mockReturnValue({ close: vi.fn() }),
  runScript: vi.fn(),
  listModels: vi.fn(),
  listAgents: vi.fn(),
  getFileDiff: vi.fn(),
  downloadFileUrl: vi.fn(),
}))

import { sendMessage } from '@/api/aiChat'
import { useAiChatStore } from '@/stores/aiChat'

describe('aiChat store model variant', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    localStorage.clear()
    vi.mocked(sendMessage).mockClear()
    vi.mocked(sendMessage).mockResolvedValue({ messageId: 'm1', model: null })
  })

  it('setSessionVariant persists and hydrateSessionVariant restores', () => {
    const s = useAiChatStore()
    s.setSessionVariant('sid1', 'high')
    expect(s.variantBySession['sid1']).toBe('high')
    expect(localStorage.getItem('check-manage:ai-chat:variant:sid1')).toBe('high')

    const s2 = useAiChatStore()
    delete s2.variantBySession['sid1']
    s2.hydrateSessionVariant('sid1')
    expect(s2.variantBySession['sid1']).toBe('high')
  })

  it('clearing the variant removes the localStorage key', () => {
    const s = useAiChatStore()
    s.setSessionVariant('sid1', 'max')
    s.setSessionVariant('sid1', '')
    expect(s.variantBySession['sid1']).toBe('')
    expect(localStorage.getItem('check-manage:ai-chat:variant:sid1')).toBeNull()
  })

  it('sendUserMessage forwards the session variant to the api', async () => {
    const s = useAiChatStore()
    s.activeSessionId = 'sid1'
    s.messages['sid1'] = []
    s.attachments['sid1'] = []
    s.streaming['sid1'] = false
    s.reasoning['sid1'] = ''
    s.thinking['sid1'] = false
    s.variantBySession['sid1'] = 'high'

    await s.sendUserMessage('hello')

    const calls = vi.mocked(sendMessage).mock.calls
    const call = calls[calls.length - 1]
    // sendMessage(sid, content, paths, model, agent, agentMentions, variant)
    expect(call[0]).toBe('sid1')
    expect(call[6]).toBe('high')
  })

  it('sends an empty variant when none is selected', async () => {
    const s = useAiChatStore()
    s.activeSessionId = 'sid1'
    s.messages['sid1'] = []
    s.attachments['sid1'] = []
    s.streaming['sid1'] = false
    s.reasoning['sid1'] = ''
    s.thinking['sid1'] = false

    await s.sendUserMessage('hello')

    const calls = vi.mocked(sendMessage).mock.calls
    const call = calls[calls.length - 1]
    expect(call[6]).toBe('')
  })
})
