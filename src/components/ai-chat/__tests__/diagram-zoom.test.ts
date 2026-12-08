/**
 * 会话图表放大（2026-12-03）：MarkdownView 里三种图的点击入口。
 *
 * 真实 MarkdownView + md-editor；ElImageViewer 用同名 stub 替换成标记 div，
 * 验证的是「点哪个元素 / 交给查看器什么 URL」，真实查看器的缩放行为由
 * e2e/ai-full/ai-chat-diagram-zoom.spec.ts 在真浏览器里覆盖。
 */
import { describe, it, expect } from 'vitest'
import { defineComponent, nextTick } from 'vue'
import { mount } from '@vue/test-utils'
import MarkdownView from '../MarkdownView.vue'
import { getPlantumlServer, plantumlHex } from '../plantuml'

const ViewerStub = defineComponent({
  name: 'ElImageViewer',
  props: { urlList: { type: Array, default: () => [] } },
  template: '<div class="stub-viewer" :data-url="urlList[0]" />',
})

function mountView(text: string) {
  return mount(MarkdownView, {
    props: { text },
    // 不 mount 真实 ElImageViewer：它要 Teleport + focus-trap，jsdom 里只会
    // 制造噪声；本文件关心的是提交给查看器的 URL。
    global: { stubs: { ElImageViewer: ViewerStub } },
  })
}

const SVG_FENCE = '```svg\n<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10"><rect width="10" height="10"/></svg>\n```'

function decodeDataUrl(url: string): string {
  return Buffer.from(url.split(',')[1], 'base64').toString('utf-8')
}

describe('MarkdownView 图表放大', () => {
  it('```svg``` 图：点击 img → 以 data URL 打开查看器', async () => {
    const wrapper = mountView(SVG_FENCE)
    expect(wrapper.find('.stub-viewer').exists()).toBe(false)
    await wrapper.find('img.markdown-view__svg').trigger('click')
    const viewer = wrapper.find('.stub-viewer')
    expect(viewer.exists()).toBe(true)
    expect(viewer.attributes('data-url')).toMatch(/^data:image\/svg\+xml;base64,/)
  })

  it('```svg``` 图：工具栏「放大查看」按钮同样打开查看器', async () => {
    const wrapper = mountView(SVG_FENCE)
    await wrapper.find('button[title="放大查看"]').trigger('click')
    expect(wrapper.find('.stub-viewer').exists()).toBe(true)
  })

  it('PlantUML 图：点击 img → 以服务器渲染图 URL 打开查看器', async () => {
    const diagram = '@startuml\nBob -> Alice: hi\n@enduml'
    const wrapper = mountView('```plantuml\n' + diagram + '\n```')
    await wrapper.find('img.markdown-view__puml-img').trigger('click')
    expect(wrapper.find('.stub-viewer').attributes('data-url'))
      .toBe(`${getPlantumlServer()}/svg/~h${plantumlHex(diagram)}`)
  })

  it('mermaid：点击 md-editor 渲染出的 svg → 序列化为 data URL 打开查看器', async () => {
    // mermaid 真实渲染依赖 getBBox 等 jsdom 没有的 API；这里直接注入
    // md-editor 渲染完成后的同构 DOM，验证根节点事件委托与序列化。
    const wrapper = mountView('正文')
    const host = document.createElement('div')
    host.className = 'md-editor-mermaid'
    host.setAttribute('data-processed', '')
    host.innerHTML = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 20 10"><rect width="20" height="10"/></svg>'
    // 注意：模板首个节点是注释 → 组件根是 fragment，wrapper.element 是挂载
    // 容器；必须挂到 .markdown-view 里才会经过 @click 委托。
    wrapper.find('.markdown-view').element.appendChild(host)

    host.querySelector('svg')!.dispatchEvent(new MouseEvent('click', { bubbles: true }))
    await nextTick()

    const viewer = wrapper.find('.stub-viewer')
    expect(viewer.exists()).toBe(true)
    const url = viewer.attributes('data-url')!
    expect(url).toMatch(/^data:image\/svg\+xml;base64,/)
    const xml = decodeDataUrl(url)
    expect(xml).toContain('<svg')
    expect(xml).toContain('viewBox="0 0 20 10"')
    // 用 viewBox 补固有尺寸（md-editor 会删掉 height）
    expect(xml).toContain('width="20"')
    expect(xml).toContain('height="10"')
  })

  it('mermaid：点复制按钮不触发放大', async () => {
    const wrapper = mountView('正文')
    const host = document.createElement('div')
    host.className = 'md-editor-mermaid'
    host.innerHTML = '<div class="md-editor-mermaid-action"><span class="md-editor-mermaid-copy">copy</span></div><svg xmlns="http://www.w3.org/2000/svg"><rect/></svg>'
    wrapper.find('.markdown-view').element.appendChild(host)

    host.querySelector('.md-editor-mermaid-copy')!.dispatchEvent(new MouseEvent('click', { bubbles: true }))
    await nextTick()
    expect(wrapper.find('.stub-viewer').exists()).toBe(false)
  })

  it('mermaid：渲染失败/未渲染时（无 data-processed）点容器不放大', async () => {
    const wrapper = mountView('正文')
    const host = document.createElement('div')
    host.className = 'md-editor-mermaid'
    // 未渲染容器：源码文本 + 可能是复制/pin 图标的 <svg>，都不能当图放大
    host.innerHTML = '<div class="md-editor-mermaid-action"><svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24"><rect/></svg></div>flowchart LR'
    wrapper.find('.markdown-view').element.appendChild(host)

    host.querySelector('svg')!.dispatchEvent(new MouseEvent('click', { bubbles: true }))
    await nextTick()
    expect(wrapper.find('.stub-viewer').exists()).toBe(false)
  })

  it('普通文本点击不打开查看器', async () => {
    const wrapper = mountView('只有正文，没有图。')
    await wrapper.find('.markdown-view').trigger('click')
    expect(wrapper.find('.stub-viewer').exists()).toBe(false)
  })
})
