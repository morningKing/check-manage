/**
 * MessageBubble 分叉入口测试（2026-12-01 fork design §2.7）：
 * - user / assistant 消息都渲染「从这里分叉」按钮；
 * - 点击把该消息回调给父级；
 * - 回合进行中禁用（streaming）。
 */
import { describe, it, expect, vi } from 'vitest'
import { mount } from '@vue/test-utils'
import MessageBubble from '@/components/ai-chat/MessageBubble.vue'
import type { AiMessage } from '@/api/aiChat'

const stubs = {
  ElIcon: { template: '<i><slot/></i>' },
  MarkdownView: { props: ['text'], template: '<div class="stub-md">{{ text }}</div>' },
  ArtifactCard: { template: '<div class="stub-artifact"/>' },
  TodoListBlock: { template: '<div class="stub-todo"/>' },
  QueryResultBlock: { template: '<div class="stub-query"/>' },
  QuestionResultCard: { template: '<div class="stub-question"/>' },
  ToolCallBubble: { template: '<div class="stub-tool"/>' },
  Thinking: { template: '<div class="stub-thinking"/>' },
  SubtaskBubble: { template: '<div class="stub-subtask"/>' },
  RunResultBlock: { template: '<div class="stub-run"/>' },
  UserMentionText: { template: '<div class="stub-mention"/>' },
  ChatFile: { template: '<div class="stub-file"/>' },
  ElImage: { template: '<img class="stub-image"/>' },
}

function mountBubble(message: AiMessage, streaming = false) {
  const onFork = vi.fn()
  const w = mount(MessageBubble, {
    props: {
      message,
      sessionId: 'sess_1',
      streaming,
      mentionFiles: [],
      runningCode: null,
      getVersions: () => [],
      fetchSubtaskMessages: vi.fn(),
      onPreview: vi.fn(),
      onRun: vi.fn(),
      onMentionPreview: vi.fn(),
      onCopy: vi.fn(),
      onEdit: vi.fn(),
      onRetryUser: vi.fn(),
      onRetryAssistant: vi.fn(),
      onFeedback: vi.fn(),
      onFork,
    },
    global: { stubs },
  })
  return { w, onFork }
}

function msg(role: 'user' | 'assistant'): AiMessage {
  return {
    id: role === 'user' ? 'u1' : 'a1',
    role,
    content: [{ type: 'text', text: '你好' }],
    createdAt: '', seq: 1,
  } as AiMessage
}

describe('MessageBubble 分叉按钮', () => {
  it('user 消息渲染分叉按钮并回调父级', async () => {
    const { w, onFork } = mountBubble(msg('user'))
    const btn = w.find('[data-test="fork-msg"]')
    expect(btn.exists()).toBe(true)
    expect(btn.attributes('title')).toContain('从这里分叉')
    await btn.trigger('click')
    expect(onFork).toHaveBeenCalledTimes(1)
    expect(onFork.mock.calls[0][0]).toMatchObject({ id: 'u1', role: 'user' })
  })

  it('assistant 消息同样可从这里分叉', async () => {
    const { w, onFork } = mountBubble(msg('assistant'))
    const btn = w.find('[data-test="fork-msg"]')
    expect(btn.exists()).toBe(true)
    await btn.trigger('click')
    expect(onFork.mock.calls[0][0]).toMatchObject({ id: 'a1', role: 'assistant' })
  })

  it('回合进行中禁用分叉按钮', () => {
    const { w } = mountBubble(msg('assistant'), true)
    expect(w.find('[data-test="fork-msg"]').attributes('disabled')).toBeDefined()
  })
})
