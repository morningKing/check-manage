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

import { useAiChatStore } from '@/stores/aiChat'

function seedStreamingSession(s: ReturnType<typeof useAiChatStore>, sid = 'sid1') {
  s.activeSessionId = sid
  s.messages[sid] = []
  s.attachments[sid] = []
  s.streaming[sid] = true
  s.reasoning[sid] = ''
  s.thinking[sid] = true
}

describe('aiChat store queued interjections', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    localStorage.clear()
  })

  it('queues while streaming and cancel removes both queue item and bubble', async () => {
    const s = useAiChatStore()
    seedStreamingSession(s)
    s.attachments['sid1'] = [{ name: 'note.txt', path: 'uploads/note.txt' }]

    await s.sendUserMessage('排队中的提问')

    expect(s.queuedBySession['sid1']).toHaveLength(1)
    expect(s.messages['sid1']).toHaveLength(1)
    expect(s.messages['sid1'][0].queued).toBe(true)
    const localId = s.messages['sid1'][0].id

    const item = s.cancelQueuedMessage('sid1', localId)
    expect(item?.content).toBe('排队中的提问')
    expect(item?.paths).toEqual(['uploads/note.txt'])
    expect(s.queuedBySession['sid1']).toHaveLength(0)
    expect(s.messages['sid1']).toHaveLength(0)
  })

  it('cancel returns null for an already-drained/unknown local id', () => {
    const s = useAiChatStore()
    seedStreamingSession(s)
    expect(s.cancelQueuedMessage('sid1', 'local_missing')).toBeNull()
  })

  it('restoreAttachments puts files back into the pending area with path dedupe', () => {
    const s = useAiChatStore()
    s.attachments['sid1'] = [{ name: 'note.txt', path: 'uploads/note.txt' }]
    s.restoreAttachments('sid1', [
      { name: 'note.txt', path: 'uploads/note.txt' },
      { name: 'data.csv', path: 'uploads/data.csv' },
    ])
    expect(s.attachments['sid1']).toEqual([
      { name: 'note.txt', path: 'uploads/note.txt' },
      { name: 'data.csv', path: 'uploads/data.csv' },
    ])
  })
})
