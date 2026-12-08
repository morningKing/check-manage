/** SessionTitle：hover 溢出时横向滚动、不溢出/无动画能力时不滚动。 */
import { describe, it, expect, vi } from 'vitest'
import { mount } from '@vue/test-utils'
import SessionTitle from '../SessionTitle.vue'

function mockOverflow(wrapper: ReturnType<typeof mount>, contentWidth: number, viewWidth: number) {
  const wrap = wrapper.find('.session-title').element as HTMLElement
  const inner = wrapper.find('.session-title__text').element as HTMLElement
  Object.defineProperty(wrap, 'clientWidth', { value: viewWidth, configurable: true })
  Object.defineProperty(inner, 'scrollWidth', { value: contentWidth, configurable: true })
  const cancel = vi.fn()
  const animate = vi.fn(() => ({ cancel }) as unknown as Animation)
  ;(inner as any).animate = animate
  return { wrap, inner, animate, cancel }
}

describe('SessionTitle', () => {
  it('渲染完整标题文本', () => {
    const wrapper = mount(SessionTitle, { props: { text: '第一条用户输入' } })
    expect(wrapper.text()).toBe('第一条用户输入')
    expect(wrapper.attributes('aria-label')).toBe('第一条用户输入')
  })

  it('悬停溢出 → 按全文宽度往返滚动，移出复位', async () => {
    const wrapper = mount(SessionTitle, { props: { text: 'A'.repeat(200) } })
    const { wrap, animate } = mockOverflow(wrapper, 600, 200)
    await wrapper.trigger('mouseenter')

    expect(wrap.classList.contains('is-scrolling')).toBe(true)
    expect(animate).toHaveBeenCalledTimes(1)
    const [frames, options] = animate.mock.calls[0] as any
    expect(frames).toEqual([
      { transform: 'translateX(0)' },
      { transform: 'translateX(-400px)' },
    ])
    expect(options.iterations).toBe(Infinity)
    expect(options.direction).toBe('alternate')

    await wrapper.trigger('mouseleave')
    expect(wrap.classList.contains('is-scrolling')).toBe(false)
  })

  it('悬停但未溢出 → 不启动动画、不解除省略号', async () => {
    const wrapper = mount(SessionTitle, { props: { text: '短标题' } })
    const { wrap, animate } = mockOverflow(wrapper, 80, 200)
    await wrapper.trigger('mouseenter')
    expect(animate).not.toHaveBeenCalled()
    expect(wrap.classList.contains('is-scrolling')).toBe(false)
  })

  it('运行环境无 animate（jsdom/老浏览器）→ 安全降级', async () => {
    const wrapper = mount(SessionTitle, { props: { text: 'A'.repeat(200) } })
    const { wrap } = mockOverflow(wrapper, 600, 200)
    const inner = wrapper.find('.session-title__text').element as any
    delete inner.animate
    await wrapper.trigger('mouseenter')
    expect(wrap.classList.contains('is-scrolling')).toBe(false)
  })

  it('悬停中文本变化 → 停止旧动画', async () => {
    const wrapper = mount(SessionTitle, { props: { text: 'A'.repeat(200) } })
    const { cancel } = mockOverflow(wrapper, 600, 200)
    await wrapper.trigger('mouseenter')
    await wrapper.setProps({ text: '换成另一个标题' })
    expect(cancel).toHaveBeenCalled()
  })
})
