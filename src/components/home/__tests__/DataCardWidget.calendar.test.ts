/** DataCardWidget 日历视图：月份范围拉取 / 403 空态 / 当天记录弹窗。 */
import { describe, it, expect, beforeEach, vi } from 'vitest'
import { defineComponent, nextTick } from 'vue'
import { mount, flushPromises } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { ElCard, ElEmpty, ElTag } from 'element-plus'

const pushMock = vi.fn()

vi.mock('vue-router', async (importOriginal) => ({
  ...(await importOriginal<any>()),
  useRouter: () => ({ push: pushMock }),
}))

vi.mock('@/utils/request', async (importOriginal) => ({
  ...(await importOriginal<any>()),
  get: vi.fn(),
}))

import { get } from '@/utils/request'
import { usePageConfigStore } from '@/stores/pageConfig'
import DataCardWidget from '../DataCardWidget.vue'

const getMock = vi.mocked(get)

const CalendarStub = defineComponent({
  name: 'CalendarView',
  props: ['data', 'fields', 'config', 'editable', 'height', 'showViewToggle'],
  emits: ['range-change', 'date-click', 'card-click'],
  template: '<div data-test="calendar-stub" />',
})

// el-dialog 会 teleport + 过渡；用轻量 stub 断言内容（v-model 仍然生效）
const DialogStub = defineComponent({
  name: 'ElDialog',
  props: ['modelValue', 'title'],
  emits: ['update:modelValue'],
  template: '<div v-if="modelValue"><div>{{ title }}</div><slot /></div>',
})

function mountCard(content: Record<string, any>) {
  return mount(DataCardWidget, {
    props: {
      content: {
        dataSource: { collection: 'news' },
        displayType: 'calendar',
        calendarDateField: 'publishDate',
        titleField: 'title',
        linkToDetail: false,
        ...content,
      } as any,
      title: '新闻日历',
    },
    global: {
      components: { ElCard, ElEmpty, ElTag, ElDialog: DialogStub },
      stubs: { CalendarView: CalendarStub, teleport: true },
    },
  })
}

beforeEach(() => {
  setActivePinia(createPinia())
  const pc = usePageConfigStore()
  pc.pageConfigs = [{
    id: 'page-news',
    name: '新闻',
    fields: [
      { id: 'f1', fieldName: 'title', label: '标题', controlType: 'text', order: 1 },
      { id: 'f2', fieldName: 'publishDate', label: '发布日期', controlType: 'date', order: 2 },
    ],
  } as any]
  getMock.mockReset()
  pushMock.mockReset()
})

describe('DataCardWidget calendar view', () => {
  it('按可视月份范围拉取（q 合并日期 $gte/$lt），记录传给日历', async () => {
    getMock.mockResolvedValue({
      data: [{ id: '1', title: 'A', publishDate: '2026-11-05' }],
      total: 1,
    } as any)
    const w = mountCard({})
    const stub = w.findComponent(CalendarStub)
    expect(stub.exists()).toBe(true)

    stub.vm.$emit('range-change', {
      start: new Date(2026, 10, 1),
      end: new Date(2026, 11, 1),
    })
    await flushPromises()

    expect(getMock).toHaveBeenCalledTimes(1)
    const [url, params, config] = getMock.mock.calls[0] as any[]
    expect(url).toBe('/news')
    expect(params.pageSize).toBe(1000)
    expect(JSON.parse(params.q)).toEqual({
      publishDate: { $gte: '2026-11-01', $lt: '2026-12-01' },
    })
    expect(config).toEqual({ silent: true })
    await nextTick()
    expect((stub.props('data') as any[]).map(r => r.id)).toEqual(['1'])
  })

  it('403 显示无权限空态', async () => {
    getMock.mockRejectedValue({ response: { status: 403 } })
    const w = mountCard({})
    w.findComponent(CalendarStub).vm.$emit('range-change', {
      start: new Date(2026, 10, 1),
      end: new Date(2026, 11, 1),
    })
    await flushPromises()
    await nextTick()
    expect(w.text()).toContain('没有该数据页的查看权限')
  })

  it('未选日期字段时显示配置提示，不发请求', async () => {
    const w = mountCard({ calendarDateField: '' })
    expect(w.findComponent(CalendarStub).exists()).toBe(false)
    expect(w.text()).toContain('请先在区块设置中选择日期字段')
    expect(getMock).not.toHaveBeenCalled()
  })

  it('点击日期打开当天记录弹窗', async () => {
    getMock.mockResolvedValue({
      data: [
        { id: '1', title: '当天文章', publishDate: '2026-11-05' },
        { id: '2', title: '次日文章', publishDate: '2026-11-06' },
      ],
      total: 2,
    } as any)
    const w = mountCard({})
    w.findComponent(CalendarStub).vm.$emit('range-change', {
      start: new Date(2026, 10, 1),
      end: new Date(2026, 11, 1),
    })
    await flushPromises()
    w.findComponent(CalendarStub).vm.$emit('date-click', new Date(2026, 10, 5))
    await nextTick()
    const text = w.text()
    expect(text).toContain('2026-11-05 的记录')
    expect(text).toContain('当天文章')
    expect(text).not.toContain('次日文章')
  })
})
