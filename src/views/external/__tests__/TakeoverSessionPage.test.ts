import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createRouter, createMemoryHistory } from 'vue-router'

vi.mock('@/api/takeover', () => ({
  getTakeoverSession: vi.fn(),
  getTakeoverMessages: vi.fn(),
  sendTakeoverMessage: vi.fn(),
  cancelTakeoverSession: vi.fn(),
}))
import * as api from '@/api/takeover'
import TakeoverSessionPage from '../TakeoverSessionPage.vue'

const TOKEN = 'tok-1'

const sessionInfo = {
  batchName: 'Q3报表批次',
  batchSeq: 7,
  inputFile: 'input.xlsx',
  title: '季度报表任务',
  childStatus: 'paused',
  batchStatus: 'running',
  expiresAt: '2026-10-26T18:00:00',
}

const messagesPayload = (childStatus = 'paused', messages: any[] = []) => ({
  childStatus,
  messages,
  total: messages.length,
  truncated: false,
})

// MarkdownView 是重组件（md-editor-v3），页面测试里换成透传 text 的轻 stub
const MdStub = { template: '<div class="mdv-stub">{{ text }}</div>', props: ['text'] }

async function mountAt(query = `?t=${TOKEN}`) {
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/', component: { template: '<div />' } },
      { path: '/takeover/session', component: TakeoverSessionPage },
    ],
  })
  router.push(`/takeover/session${query}`)
  await router.isReady()
  const w = mount(TakeoverSessionPage, {
    global: { plugins: [router], stubs: { MarkdownView: MdStub } },
  })
  await flushPromises()
  return w
}

const setDocumentHidden = (hidden: boolean) => {
  Object.defineProperty(document, 'hidden', { value: hidden, configurable: true })
}

beforeEach(() => {
  vi.clearAllMocks()
  vi.mocked(api.getTakeoverSession).mockResolvedValue(sessionInfo)
  vi.mocked(api.getTakeoverMessages).mockResolvedValue(messagesPayload())
  vi.mocked(api.sendTakeoverMessage).mockResolvedValue({ queued: true })
  vi.mocked(api.cancelTakeoverSession).mockResolvedValue({ queued: true, childStatus: 'running' })
})

afterEach(() => {
  vi.useRealTimers()
  setDocumentHidden(false)
})

describe('TakeoverSessionPage', () => {
  it('missing token renders error card without any API call', async () => {
    const w = await mountAt('')
    expect(w.find('[data-test="error-card"]').exists()).toBe(true)
    expect(w.text()).toContain('链接无效或已过期')
    expect(api.getTakeoverSession).not.toHaveBeenCalled()
    expect(api.getTakeoverMessages).not.toHaveBeenCalled()
    expect(api.sendTakeoverMessage).not.toHaveBeenCalled()
    w.unmount()
  })

  it('renders batch header and history messages', async () => {
    const msgs = [
      { id: 'm1', role: 'user', content: '帮我跑一下报表', createdAt: null },
      {
        id: 'm2',
        role: 'assistant',
        content: [
          { type: 'reasoning', text: '思考中……' },
          { type: 'text', text: '好的，**报表**已生成。' },
          { type: 'tool_use', name: 'run_sql' },
        ],
        createdAt: null,
      },
      { id: 'm3', role: 'system', content: 'internal', createdAt: null },
    ]
    vi.mocked(api.getTakeoverMessages).mockResolvedValue(messagesPayload('paused', msgs))

    const w = await mountAt()
    expect(api.getTakeoverSession).toHaveBeenCalledWith(TOKEN)
    expect(api.getTakeoverMessages).toHaveBeenCalledWith(TOKEN)

    // 顶栏：批名 + seq + 输入文件 + 状态徽标
    expect(w.text()).toContain('Q3报表批次')
    expect(w.text()).toContain('#7')
    expect(w.text()).toContain('input.xlsx')
    expect(w.text()).toContain('已暂停（可接管）')

    // user 气泡渲染原文本
    const userBubble = w.find('.msg--user .msg__bubble')
    expect(userBubble.exists()).toBe(true)
    expect(userBubble.text()).toBe('帮我跑一下报表')

    // assistant 的 text part 走 MarkdownView（此处为 stub）
    const mdStubs = w.findAll('.mdv-stub')
    expect(mdStubs).toHaveLength(1)
    expect(mdStubs[0].text()).toBe('好的，**报表**已生成。')

    // reasoning / tool part 折叠为「内部过程」面板（默认收起，N 项计数）
    const panel = w.find('[data-test="internal-panel"]')
    expect(panel.exists()).toBe(true)
    expect(panel.text()).toContain('内部过程 2 项')
    expect(w.find('[data-test="internal-body"]').exists()).toBe(false)

    // 其余 role（system）跳过
    expect(w.findAll('.msg')).toHaveLength(2)

    // token 不落 localStorage
    expect(localStorage.setItem).not.toHaveBeenCalled()
    w.unmount()
  })

  it('running childStatus disables input with busy hint', async () => {
    vi.mocked(api.getTakeoverMessages).mockResolvedValue(messagesPayload('running'))
    const w = await mountAt()
    const textarea = w.find('textarea')
    expect(textarea.attributes('disabled')).toBeDefined()
    expect(w.text()).toContain('任务执行中')
    w.unmount()
  })

  it('interrupt: two-step confirm, only second click calls the API', async () => {
    vi.mocked(api.getTakeoverMessages).mockResolvedValue(messagesPayload('running'))
    const w = await mountAt()
    const stop = w.find('[data-test="stop-btn"]')
    expect(stop.exists()).toBe(true)
    expect(stop.text()).toBe('中断任务')

    await stop.trigger('click')
    await flushPromises()
    expect(w.find('[data-test="stop-btn"]').text()).toBe('再点一次确认中断')
    expect(api.cancelTakeoverSession).not.toHaveBeenCalled()

    await w.find('[data-test="stop-btn"]').trigger('click')
    await flushPromises()
    expect(api.cancelTakeoverSession).toHaveBeenCalledWith(TOKEN)
    expect(w.find('[data-test="cancel-notice"]').exists()).toBe(true)
    expect(w.find('[data-test="conflict-warning"]').exists()).toBe(false)
    w.unmount()
  })

  it('interrupt on terminal child: 409 surfaces inline warning, no notice', async () => {
    vi.mocked(api.getTakeoverMessages).mockResolvedValue(messagesPayload('running'))
    vi.mocked(api.cancelTakeoverSession).mockRejectedValueOnce({
      response: {
        status: 409,
        data: { error: { code: 'STATE_CONFLICT', message: '子任务已结束（completed），无法取消' } },
      },
    })
    const w = await mountAt()
    const stop = () => w.find('[data-test="stop-btn"]')
    await stop().trigger('click')   // 武装
    await stop().trigger('click')   // 确认
    await flushPromises()

    const warning = w.find('[data-test="conflict-warning"]')
    expect(warning.exists()).toBe(true)
    expect(warning.text()).toBe('子任务已结束（completed），无法取消')
    expect(w.find('[data-test="cancel-notice"]').exists()).toBe(false)
    w.unmount()
  })

  it('after cancel lands (status leaves busy): notice cleared, button gone, input unlocked', async () => {
    vi.mocked(api.getTakeoverMessages).mockResolvedValue(messagesPayload('running'))
    const w = await mountAt()
    const stop = () => w.find('[data-test="stop-btn"]')
    await stop().trigger('click')
    await stop().trigger('click')
    await flushPromises()
    expect(w.find('[data-test="cancel-notice"]').exists()).toBe(true)

    // worker 收口后轮询带回 cancelled：中断提示清掉、按钮消失、输入恢复
    vi.mocked(api.getTakeoverMessages).mockResolvedValue(messagesPayload('cancelled'))
    document.dispatchEvent(new Event('visibilitychange'))
    await flushPromises()
    expect(w.find('[data-test="cancel-notice"]').exists()).toBe(false)
    expect(stop().exists()).toBe(false)
    expect(w.find('textarea').attributes('disabled')).toBeUndefined()
    w.unmount()
  })

  it('paused allows sending; success clears input and polls messages immediately', async () => {
    const w = await mountAt()
    const textarea = w.find('textarea')
    expect(textarea.attributes('disabled')).toBeUndefined()

    await textarea.setValue('请重新核对数字')
    await textarea.trigger('keydown.enter')
    await flushPromises()

    expect(api.sendTakeoverMessage).toHaveBeenCalledWith(TOKEN, '请重新核对数字')
    expect((w.find('textarea').element as HTMLTextAreaElement).value).toBe('')
    // 初始加载 1 次 + 发送成功后立即再拉 1 次
    expect(vi.mocked(api.getTakeoverMessages).mock.calls.length).toBe(2)
    w.unmount()
  })

  it('completed childStatus still allows sending', async () => {
    vi.mocked(api.getTakeoverMessages).mockResolvedValue(messagesPayload('completed'))
    const w = await mountAt()
    expect(w.find('textarea').attributes('disabled')).toBeUndefined()
    await w.find('textarea').setValue('补充一点')
    await w.find('textarea').trigger('keydown.enter')
    await flushPromises()
    expect(api.sendTakeoverMessage).toHaveBeenCalledWith(TOKEN, '补充一点')
    w.unmount()
  })

  it('409 on send surfaces the backend message inline, keeps input', async () => {
    vi.mocked(api.sendTakeoverMessage).mockRejectedValueOnce({
      response: {
        status: 409,
        data: { error: { code: 'CHILD_RUNNING', message: '任务执行中，请外部系统先暂停后再接管' } },
      },
    })
    const w = await mountAt()
    await w.find('textarea').setValue('抢一下控制权')
    await w.find('textarea').trigger('keydown.enter')
    await flushPromises()

    const warning = w.find('[data-test="conflict-warning"]')
    expect(warning.exists()).toBe(true)
    expect(warning.text()).toBe('任务执行中，请外部系统先暂停后再接管')
    // 输入保留便于重试，且不升级为整页错误卡
    expect((w.find('textarea').element as HTMLTextAreaElement).value).toBe('抢一下控制权')
    expect(w.find('[data-test="error-card"]').exists()).toBe(false)
    w.unmount()
  })

  it('404 on load renders full error card', async () => {
    vi.mocked(api.getTakeoverSession).mockRejectedValue({
      response: { status: 404, data: { error: { code: 'NOT_FOUND', message: 'session not found' } } },
    })
    const w = await mountAt()
    expect(w.find('[data-test="error-card"]').exists()).toBe(true)
    expect(w.find('textarea').exists()).toBe(false)
    w.unmount()
  })

  it('polls messages every 3s, skips while hidden, resumes on visible, cleans up on unmount', async () => {
    // fake timers 必须在 mount 之前装好，轮询 interval 才会被 fake 时钟接管
    vi.useFakeTimers()
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [
        { path: '/', component: { template: '<div />' } },
        { path: '/takeover/session', component: TakeoverSessionPage },
      ],
    })
    router.push(`/takeover/session?t=${TOKEN}`)
    await router.isReady()
    const w = mount(TakeoverSessionPage, {
      global: { plugins: [router], stubs: { MarkdownView: MdStub } },
    })
    // fake timers 下用 advanceTimersByTimeAsync 冲刷初始加载的 promise 链
    await vi.advanceTimersByTimeAsync(0)

    const calls = () => vi.mocked(api.getTakeoverMessages).mock.calls.length
    const countAfterLoad = calls()
    expect(countAfterLoad).toBe(1)

    // 3s 一轮
    await vi.advanceTimersByTimeAsync(3000)
    expect(calls()).toBe(countAfterLoad + 1)
    await vi.advanceTimersByTimeAsync(3000)
    expect(calls()).toBe(countAfterLoad + 2)

    // 页面不可见时跳过
    setDocumentHidden(true)
    await vi.advanceTimersByTimeAsync(6000)
    expect(calls()).toBe(countAfterLoad + 2)

    // 回到前台：visibilitychange 立即补拉一次
    setDocumentHidden(false)
    document.dispatchEvent(new Event('visibilitychange'))
    await vi.advanceTimersByTimeAsync(0)
    expect(calls()).toBe(countAfterLoad + 3)

    // 卸载后：定时器与 visibilitychange 监听都已清理
    w.unmount()
    await vi.advanceTimersByTimeAsync(9000)
    document.dispatchEvent(new Event('visibilitychange'))
    await vi.advanceTimersByTimeAsync(0)
    expect(calls()).toBe(countAfterLoad + 3)
  })

  // -------------------------------------------------------------------------
  // 体验增强（2026-11-28）：断线横幅 / 截断提示 / 时间戳 / 智能滚动 /
  // 404 草稿保留 / 乐观 UI / 字数上限 / 过期分级
  // -------------------------------------------------------------------------

  it('disconnect banner: single failure silent, 2 consecutive show, retry clears', async () => {
    vi.useFakeTimers()
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [
        { path: '/', component: { template: '<div />' } },
        { path: '/takeover/session', component: TakeoverSessionPage },
      ],
    })
    router.push(`/takeover/session?t=${TOKEN}`)
    await router.isReady()
    const w = mount(TakeoverSessionPage, {
      global: { plugins: [router], stubs: { MarkdownView: MdStub } },
    })
    await vi.advanceTimersByTimeAsync(0)
    const banner = () => w.find('[data-test="disconnect-banner"]')
    expect(banner().exists()).toBe(false)

    // 第 1 轮失败：静默（防一次抖动闪烁）
    vi.mocked(api.getTakeoverMessages).mockRejectedValueOnce({ request: {} })
    await vi.advanceTimersByTimeAsync(3000)
    await vi.advanceTimersByTimeAsync(0)
    expect(banner().exists()).toBe(false)

    // 第 2 轮连续失败：亮横幅
    vi.mocked(api.getTakeoverMessages).mockRejectedValueOnce({ request: {} })
    await vi.advanceTimersByTimeAsync(3000)
    await vi.advanceTimersByTimeAsync(0)
    expect(banner().exists()).toBe(true)
    expect(banner().text()).toContain('连接中断')

    // 「立即重试」当场拉一轮，成功即清
    await banner().find('[data-test="retry-now-btn"]').trigger('click')
    await vi.advanceTimersByTimeAsync(0)
    expect(banner().exists()).toBe(false)
    w.unmount()
  })

  it('truncated payload shows hint with total count', async () => {
    const msgs = [
      { id: 'm1', role: 'user', content: 'a', createdAt: null },
      { id: 'm2', role: 'assistant', content: 'b', createdAt: null },
    ]
    vi.mocked(api.getTakeoverMessages).mockResolvedValue({
      childStatus: 'paused', messages: msgs, total: 250, truncated: true,
    })
    const w = await mountAt()
    const hint = w.find('[data-test="truncated-hint"]')
    expect(hint.exists()).toBe(true)
    expect(hint.text()).toContain('最近 2 条')
    expect(hint.text()).toContain('共 250 条')
    w.unmount()
  })

  it('renders message timestamps when createdAt present', async () => {
    const msgs = [
      { id: 'm1', role: 'user', content: 'q', createdAt: '2026-11-28T21:30:00' },
      { id: 'm2', role: 'assistant', content: 'r', createdAt: '2026-11-27T09:05:00' },
    ]
    vi.mocked(api.getTakeoverMessages).mockResolvedValue(messagesPayload('paused', msgs))
    const w = await mountAt()
    const times = w.findAll('.msg__time')
    expect(times).toHaveLength(2)
    expect(times[0].text()).toBe('11-28 21:30')
    expect(times[1].text()).toBe('11-27 09:05')
    w.unmount()
  })

  it('scrolling up keeps position on new messages and offers jump-to-latest', async () => {
    // rAF 同步执行，让 pinToBottom 的二次校准可观测
    vi.stubGlobal('requestAnimationFrame', (cb: FrameRequestCallback) => { cb(0); return 1 })
    const w = await mountAt()
    const list = w.find('[data-test="messages"]').element as HTMLElement
    Object.defineProperty(list, 'scrollHeight', { value: 2000, configurable: true })
    Object.defineProperty(list, 'clientHeight', { value: 300, configurable: true })
    let st = 0
    // 模拟浏览器钳制：scrollTop 写入值被夹到 [0, scrollHeight - clientHeight]
    const MAX_SCROLL = 1700   // 2000 - 300
    Object.defineProperty(list, 'scrollTop', {
      get: () => st,
      set: (v: number) => { st = Math.min(Math.max(0, v), MAX_SCROLL) },
      configurable: true,
    })

    // 用户上翻离开贴底阈值
    st = 500
    await w.find('[data-test="messages"]').trigger('scroll')
    expect(w.find('[data-test="jump-latest"]').exists()).toBe(false)

    // 新消息到达：不强制拽底，累计未读并浮出「回到底部」按钮
    vi.mocked(api.getTakeoverMessages).mockResolvedValue(messagesPayload('paused', [
      { id: 'm1', role: 'user', content: 'q', createdAt: null },
      { id: 'm2', role: 'assistant', content: 'r', createdAt: null },
    ]))
    document.dispatchEvent(new Event('visibilitychange'))
    await flushPromises()
    const jump = w.find('[data-test="jump-latest"]')
    expect(jump.exists()).toBe(true)
    expect(jump.text()).toContain('1 条新消息')
    expect(st).toBe(500)

    // 点击回到底部：强制吸附并清零未读
    await jump.trigger('click')
    await flushPromises()
    expect(st).toBe(1700)
    expect(w.find('[data-test="jump-latest"]').exists()).toBe(false)
    vi.unstubAllGlobals()
    w.unmount()
  })

  it('404 mid-session keeps draft and reload restores the card with it', async () => {
    const w = await mountAt()
    await w.find('textarea').setValue('重新核对数字')

    // 轮询撞 404 → 整页错误卡，但草稿保留并明示
    vi.mocked(api.getTakeoverMessages).mockRejectedValueOnce({
      response: { status: 404, data: { error: { code: 'NOT_FOUND', message: 'session not found' } } },
    })
    document.dispatchEvent(new Event('visibilitychange'))
    await flushPromises()
    expect(w.find('[data-test="error-card"]').exists()).toBe(true)
    expect(w.find('textarea').exists()).toBe(false)
    expect(w.find('[data-test="draft-kept"]').text()).toContain('6 字')

    // 重新加载成功 → 主卡恢复，草稿原样保留
    await w.find('[data-test="retry-btn"]').trigger('click')
    await flushPromises()
    expect(w.find('[data-test="error-card"]').exists()).toBe(false)
    expect((w.find('textarea').element as HTMLTextAreaElement).value).toBe('重新核对数字')
    w.unmount()
  })

  it('internal panel: expands to tool command/result, reasoning, subtask; collapses back', async () => {
    const msgs = [
      {
        id: 'm2', role: 'assistant', createdAt: null,
        content: [
          { type: 'reasoning', text: '先确认环境' },
          { type: 'tool_use', name: 'bash', title: 'pwd && ls',
            input: { command: 'pwd && ls' }, result: 'workspace 文件列表',
            status: 'completed', durationMs: 378 },
          { type: 'subtask_use', agent: 'general', description: 'Generate slogans', status: 'completed' },
          { type: 'text', text: '已完成。' },
        ],
      },
    ]
    vi.mocked(api.getTakeoverMessages).mockResolvedValue(messagesPayload('paused', msgs))
    const w = await mountAt()
    expect(w.find('[data-test="internal-body"]').exists()).toBe(false)
    expect(w.find('[data-test="internal-panel"]').text()).toContain('内部过程 3 项')

    // 展开：按 part 原始顺序渲染思考/工具/子代理条目
    await w.find('[data-test="internal-panel"] .msg__internal-toggle').trigger('click')
    const body = w.find('[data-test="internal-body"]')
    expect(body.exists()).toBe(true)
    const items = body.findAll('.internal-item')
    expect(items).toHaveLength(3)
    expect(items[0].text()).toContain('先确认环境')
    expect(items[1].text()).toContain('bash · pwd && ls')
    expect(items[1].text()).toContain('workspace 文件列表')
    expect(items[1].text()).toContain('378ms')
    expect(items[2].text()).toContain('子代理 general：Generate slogans')
    // text 段仍走 MarkdownView
    expect(w.find('.mdv-stub').text()).toBe('已完成。')

    // 再点收起
    await w.find('[data-test="internal-panel"] .msg__internal-toggle').trigger('click')
    expect(w.find('[data-test="internal-body"]').exists()).toBe(false)
    w.unmount()
  })

  it('optimistic send: pending bubble at once, removed when server catches up', async () => {
    const w = await mountAt()
    await w.find('textarea').setValue('请核对三季度的数')
    await w.find('textarea').trigger('keydown.enter')
    await flushPromises()

    // 202 后立即出现本地「发送中…」气泡，输入已清空
    const badge = w.find('[data-test="pending-badge"]')
    expect(badge.exists()).toBe(true)
    expect(badge.text()).toBe('发送中…')
    expect(w.find('.msg--user .msg__bubble').text()).toBe('请核对三季度的数')
    expect((w.find('textarea').element as HTMLTextAreaElement).value).toBe('')

    // 服务端落库同文 user 消息 → 本地副本对账移除
    vi.mocked(api.getTakeoverMessages).mockResolvedValue(messagesPayload('paused', [
      { id: 'm1', role: 'user', content: '请核对三季度的数', createdAt: null },
    ]))
    document.dispatchEvent(new Event('visibilitychange'))
    await flushPromises()
    expect(w.find('[data-test="pending-badge"]').exists()).toBe(false)
    expect(w.findAll('.msg')).toHaveLength(1)
    w.unmount()
  })

  it('optimistic send: unmatched after 3 reconciles marks 未确认送达, keeps text', async () => {
    const w = await mountAt()
    await w.find('textarea').setValue('这条可能丢')
    await w.find('textarea').trigger('keydown.enter')
    await flushPromises()
    expect(w.find('[data-test="pending-badge"]').text()).toBe('发送中…')   // 对账 1 次

    // 连续 3 轮未在服务端消息中现身 → 标记「未确认送达」，原文保留可复制重发
    document.dispatchEvent(new Event('visibilitychange'))
    await flushPromises()
    expect(w.find('[data-test="pending-badge"]').text()).toBe('发送中…')   // 对账 2 次
    document.dispatchEvent(new Event('visibilitychange'))
    await flushPromises()
    expect(w.find('[data-test="pending-badge"]').text()).toBe('未确认送达') // 对账 3 次
    expect(w.find('.msg--user .msg__bubble').text()).toBe('这条可能丢')
    w.unmount()
  })

  it('char counter: warns near limit, blocks send over 20000', async () => {
    const w = await mountAt()
    const counter = w.find('[data-test="char-count"]')
    expect(counter.text()).toBe('0/20000')

    // >90% 琥珀预警
    await w.find('textarea').setValue('x'.repeat(18001))
    expect(counter.classes()).toContain('is-warn')
    expect(counter.classes()).not.toContain('is-over')

    // 超限红字 + 发送禁用（按钮与 Enter 双通道都不出请求）
    await w.find('textarea').setValue('x'.repeat(20001))
    expect(counter.classes()).toContain('is-over')
    expect(w.find('.takeover-composer__send').attributes('disabled')).toBeDefined()
    await w.find('.takeover-composer__send').trigger('click')
    await w.find('textarea').trigger('keydown.enter')
    await flushPromises()
    expect(api.sendTakeoverMessage).not.toHaveBeenCalled()
    w.unmount()
  })

  it('expiry hint levels: normal / expiring / expired', async () => {
    // 组件按本地时区解析 naive ISO，测试同样本地构造，避免时区偏移
    const localIso = (d: Date) => {
      const p = (n: number) => String(n).padStart(2, '0')
      return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}T${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`
    }

    vi.mocked(api.getTakeoverSession).mockResolvedValue({
      ...sessionInfo,
      expiresAt: localIso(new Date(Date.now() + 30 * 60000)),
    })
    let w = await mountAt()
    let exp = w.find('.takeover-topbar__expires')
    expect(exp.classes()).toContain('is-expiring')
    expect(exp.text()).toContain('链接将于')
    w.unmount()

    vi.mocked(api.getTakeoverSession).mockResolvedValue({
      ...sessionInfo,
      expiresAt: localIso(new Date(Date.now() + 5 * 60000)),
    })
    w = await mountAt()
    expect(w.find('.takeover-topbar__expires').classes()).toContain('is-expired')
    w.unmount()

    vi.mocked(api.getTakeoverSession).mockResolvedValue({
      ...sessionInfo,
      expiresAt: localIso(new Date(Date.now() - 60000)),
    })
    w = await mountAt()
    expect(w.find('.takeover-topbar__expires').text()).toContain('链接已过期')
    w.unmount()
  })
})
