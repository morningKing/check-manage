/**
 * LogViewer 组件单元测试（2026-10-14 spec §6；2026-12-05 动态页签改造）：
 * 轮询/暂停/筛选/轮转/裁剪/切文件 + `/ai/logs/files` 可用清单过滤。
 *
 * request.get 同时服务 `/ai/logs/files`（可用清单）与 `/ai/logs/tail`（跟尾），
 * 这里按 URL 分流：tail 用队列喂响应，计数也只统计 tail 调用——否则 files
 * 轮询会把 mockResolvedValueOnce 序列和调用次数断言打乱。
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { defineComponent, nextTick, ref } from 'vue'

const mockGet = vi.fn()
vi.mock('@/utils/request', () => ({
  get: (...args: unknown[]) => mockGet(...args),
}))

import LogViewer from '../LogViewer.vue'

function resp(over: Record<string, unknown> = {}) {
  return {
    file: 'chat', offset: 10, size: 10, rotated: false,
    truncated: false, missing: false, lines: [], ...over,
  }
}

const FILES_RESP = {
  files: [
    { name: 'chat', label: 'ai-chat.log', exists: true, size: 10 },
    { name: 'serve', label: 'oc-serve.log', exists: true, size: 10 },
  ],
}

let tailQueue: Array<Record<string, unknown>> = []
function queueTail(...vals: Array<Record<string, unknown>>) {
  tailQueue.push(...vals)
}
function tailCalls() {
  return mockGet.mock.calls.filter((c) => c[0] === '/ai/logs/tail')
}
function lastTailCall() {
  const calls = tailCalls()
  return calls[calls.length - 1]
}

async function mountView() {
  const wrapper = mount(LogViewer)
  await flushPromises()
  return wrapper
}

describe('LogViewer', () => {
  beforeEach(() => {
    vi.useFakeTimers()
    mockGet.mockReset()
    tailQueue = []
    mockGet.mockImplementation((url: string) => {
      if (url === '/ai/logs/files') return Promise.resolve(FILES_RESP)
      if (url === '/ai/logs/tail') {
        return Promise.resolve(tailQueue.length ? tailQueue.shift() : resp())
      }
      return Promise.resolve({})
    })
  })
  afterEach(() => {
    vi.useRealTimers()
  })

  it('首次哨兵 offset=-1，随后按返回 offset 增量轮询', async () => {
    queueTail(resp({ lines: ['alpha'], offset: 10 }),
              resp({ lines: ['beta'], offset: 20 }))
    const wrapper = await mountView()
    expect(lastTailCall()).toEqual(['/ai/logs/tail',
      { file: 'chat', offset: -1, limit: 300 }, { silent: true }])
    expect(wrapper.text()).toContain('alpha')
    await vi.advanceTimersByTimeAsync(1500)
    await flushPromises()
    expect(lastTailCall()).toEqual(['/ai/logs/tail',
      { file: 'chat', offset: 10, limit: 300 }, { silent: true }])
    expect(wrapper.text()).toContain('beta')
    wrapper.unmount()
  })

  it('暂停停表不发 tail 请求，继续立即补拉', async () => {
    const wrapper = await mountView()
    const calls = tailCalls().length
    await wrapper.find('[data-test="pause-btn"]').trigger('click')
    await vi.advanceTimersByTimeAsync(5000)
    expect(tailCalls().length).toBe(calls)
    await wrapper.find('[data-test="pause-btn"]').trigger('click')
    await flushPromises()
    expect(tailCalls().length).toBe(calls + 1)
    wrapper.unmount()
  })

  it('关键字筛选只渲染命中行并计数', async () => {
    queueTail(resp({ lines: ['gate hit', 'other line', 'gate again'], offset: 30 }))
    const wrapper = await mountView()
    await wrapper.find('[data-test="filter-input"] input').setValue('gate')
    await flushPromises()
    expect(wrapper.text()).toContain('gate hit')
    expect(wrapper.text()).not.toContain('other line')
    expect(wrapper.text()).toContain('命中 2 / 共 3')
    wrapper.unmount()
  })

  it('rotated 响应清缓冲并插分隔线', async () => {
    queueTail(resp({ lines: ['old1'], offset: 999 }),
              resp({ rotated: true, lines: ['new1'], offset: 5 }))
    const wrapper = await mountView()
    expect(wrapper.text()).toContain('old1')
    await vi.advanceTimersByTimeAsync(1500)
    await flushPromises()
    expect(wrapper.text()).toContain('文件已轮转')
    expect(wrapper.text()).not.toContain('old1')
    expect(wrapper.text()).toContain('new1')
    wrapper.unmount()
  })

  it('超出缓冲上限裁剪最早行并显示标记', async () => {
    const many = Array.from({ length: 5200 },
      (_, i) => `#${String(i).padStart(4, '0')}#`)
    queueTail(resp({ lines: many, offset: 1 }))
    const wrapper = await mountView()
    expect(wrapper.text()).toContain('已裁剪更早日志')
    expect(wrapper.text()).toContain('#5199#')
    expect(wrapper.text()).not.toContain('#0999#')
    expect(wrapper.text()).toContain('#1000#')
    wrapper.unmount()
  })

  it('文件切换重置 offset 并请求新文件', async () => {
    const wrapper = await mountView()
    // 广播组件事件直驱 v-model + change（jsdom 里 radio label 点击不可靠，
    // 真实浏览器行为由 E2E 覆盖）
    const group = wrapper.findComponent({ name: 'ElRadioGroup' })
    group.vm.$emit('update:modelValue', 'serve')
    group.vm.$emit('change', 'serve')
    await flushPromises()
    expect(lastTailCall()).toEqual(['/ai/logs/tail',
      { file: 'serve', offset: -1, limit: 300 }, { silent: true }])
    wrapper.unmount()
  })

  it('动态页签：只渲染 exists && size>0 的日志', async () => {
    mockGet.mockImplementation((url: string) => {
      if (url === '/ai/logs/files') {
        return Promise.resolve({
          files: [
            { name: 'chat', label: 'ai-chat.log', exists: true, size: 10 },
            { name: 'serve', label: 'oc-serve.log', exists: true, size: 0 },
            { name: 'proxy-mcp', label: 'proxy-mcp.log', exists: false, size: 0 },
          ],
        })
      }
      return Promise.resolve(resp())
    })
    const wrapper = await mountView()
    const labels = wrapper.findAll('.el-radio-button').map((b) => b.text())
    expect(labels).toEqual(['ai-chat.log'])
    wrapper.unmount()
  })

  it('missing 响应显示等待文案', async () => {
    queueTail(resp({ missing: true, lines: [] }))
    const wrapper = await mountView()
    expect(wrapper.text()).toContain('暂无日志文件（等待产生）')
    expect(lastTailCall()).toEqual(['/ai/logs/tail',
      { file: 'chat', offset: -1, limit: 300 }, { silent: true }])
    wrapper.unmount()
  })

  it('keep-alive 导航离开停轮询，返回立即补拉并恢复定时', async () => {
    // 宿主复刻 ContentArea 的 <keep-alive>：导航离开只触发 deactivated，不触发 unmounted
    const Host = defineComponent({
      components: { LogViewer },
      template: '<KeepAlive><LogViewer v-if="show" /></KeepAlive>',
      setup() { return { show: ref(true) } },
    })
    const wrapper = mount(Host)
    await flushPromises()
    // 首次挂载 activated 与 mounted 同批触发，不应产生第二次重复 tail 请求
    expect(tailCalls().length).toBe(1)
    ;(wrapper.vm as unknown as { show: boolean }).show = false
    await nextTick()
    await flushPromises()
    const calls = tailCalls().length
    await vi.advanceTimersByTimeAsync(5000)
    expect(tailCalls().length).toBe(calls)
    ;(wrapper.vm as unknown as { show: boolean }).show = true
    await flushPromises()
    expect(tailCalls().length).toBe(calls + 1)
    await vi.advanceTimersByTimeAsync(1500)
    await flushPromises()
    expect(tailCalls().length).toBe(calls + 2)
    wrapper.unmount()
  })

  it('keep-alive 页面已离开时，浏览器 tab 切回不复活轮询', async () => {
    const Host = defineComponent({
      components: { LogViewer },
      template: '<KeepAlive><LogViewer v-if="show" /></KeepAlive>',
      setup() { return { show: ref(true) } },
    })
    const wrapper = mount(Host)
    await flushPromises()
    expect(tailCalls().length).toBe(1)

    // 导航离开：deactivated 停表，但组件仍存活、visibilitychange 监听仍在
    ;(wrapper.vm as unknown as { show: boolean }).show = false
    await nextTick()
    await flushPromises()
    const calls = tailCalls().length

    // 模拟浏览器 tab 切走再切回（隐藏属性为 jsdom 原型 getter，按实例遮蔽后还原）
    const origHidden = Object.getOwnPropertyDescriptor(document, 'hidden')
    try {
      Object.defineProperty(document, 'hidden', { value: true, configurable: true, writable: true })
      document.dispatchEvent(new Event('visibilitychange'))
      Object.defineProperty(document, 'hidden', { value: false, configurable: true, writable: true })
      document.dispatchEvent(new Event('visibilitychange'))
    } finally {
      if (origHidden) Object.defineProperty(document, 'hidden', origHidden)
      else delete (document as unknown as { hidden?: boolean }).hidden
    }
    await flushPromises()

    // deactivated 期间 visibilitychange 不得复活轮询（1.5s 定时也不得空转）
    expect(tailCalls().length).toBe(calls)
    await vi.advanceTimersByTimeAsync(10_000)
    await flushPromises()
    expect(tailCalls().length).toBe(calls)

    // 真正返回该路由：activated 补拉并恢复定时
    ;(wrapper.vm as unknown as { show: boolean }).show = true
    await flushPromises()
    expect(tailCalls().length).toBe(calls + 1)
    await vi.advanceTimersByTimeAsync(1500)
    await flushPromises()
    expect(tailCalls().length).toBe(calls + 2)
    wrapper.unmount()
  })

  it('切文件后在途响应作废，不污染新文件缓冲', async () => {
    // 首 tail 请求挂起不决，制造"响应在途时切文件"的时序
    let resolveFirst: (v: unknown) => void = () => {}
    let firstTail = true
    mockGet.mockImplementation((url: string) => {
      if (url === '/ai/logs/files') return Promise.resolve(FILES_RESP)
      if (!firstTail) {
        return Promise.resolve(resp({ file: 'serve', lines: ['serve-line'], offset: 7 }))
      }
      firstTail = false
      return new Promise((r) => { resolveFirst = r })
    })
    const wrapper = await mountView()

    const group = wrapper.findComponent({ name: 'ElRadioGroup' })
    group.vm.$emit('update:modelValue', 'serve')
    group.vm.$emit('change', 'serve')
    await flushPromises()
    expect(wrapper.text()).toContain('serve-line')

    // 旧 chat 响应此刻才落地：必须被 epoch 守卫丢弃
    resolveFirst(resp({ file: 'chat', lines: ['stale-chat-line'], offset: 999 }))
    await flushPromises()
    expect(wrapper.text()).not.toContain('stale-chat-line')
    wrapper.unmount()
  })
})
