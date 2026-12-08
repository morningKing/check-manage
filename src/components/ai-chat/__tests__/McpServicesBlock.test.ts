import { describe, it, expect } from 'vitest'
import { mount } from '@vue/test-utils'
import McpServicesBlock from '@/components/ai-chat/McpServicesBlock.vue'

describe('McpServicesBlock — 紧凑展示（默认不铺工具与描述）', () => {
  it('默认只显示服务、状态与分组；点分组才出工具名，点工具才出描述', async () => {
    const w = mount(McpServicesBlock, {
      props: {
        servers: [
          { name: 'check-manage', status: 'connected', tools: [
            { name: 'list_collections', description: '列出集合' },
            { name: 'run_python', description: '' },
          ] },
        ],
      },
    })

    const text = w.text()
    expect(text).toContain('MCP 服务 (1)')
    expect(text).toContain('check-manage')
    expect(text).toContain('已连接')
    expect(text).toContain('2 个工具')
    expect(text).toContain('其他')
    // 默认不铺工具清单和长描述
    expect(text).not.toContain('list_collections')
    expect(text).not.toContain('列出集合')

    // 展开分组 → 工具名可见，描述仍收起
    await w.find('.mcp-group').trigger('click')
    expect(w.text()).toContain('list_collections')
    expect(w.text()).toContain('run_python')
    expect(w.text()).not.toContain('列出集合')

    // 点工具 → 显示完整描述；再点收起
    const tool = w.findAll('.mcp-tool').find(t => t.text() === 'list_collections')!
    await tool.trigger('click')
    expect(w.text()).toContain('列出集合')
    await tool.trigger('click')
    expect(w.text()).not.toContain('列出集合')
  })

  it('无服务时显示兜底文案', () => {
    const w = mount(McpServicesBlock, { props: { servers: [] } })
    expect(w.text()).toContain('未获取到')
  })

  it('按 group_name 分组，「其他」固定排最后', async () => {
    const w = mount(McpServicesBlock, {
      props: {
        servers: [
          { name: 'check-manage', status: 'connected', tools: [
            { name: 'query_collection', description: '查', group: 'data-query', group_name: '数据查询' },
            { name: 'run_python', description: '跑', group: 'exec', group_name: '通用执行与产物' },
            { name: 'mystery_tool', description: '无组' },
          ] },
        ],
      },
    })

    const chips = w.findAll('.mcp-group').map(c => c.text())
    expect(chips.some(t => t.includes('数据查询'))).toBe(true)
    expect(chips.some(t => t.includes('通用执行与产物'))).toBe(true)
    expect(chips[chips.length - 1]).toContain('其他')

    // 工具在各自分组内，未展开时都不显示
    expect(w.text()).not.toContain('query_collection')
    const groups = w.findAll('.mcp-group')
    await groups[0].trigger('click')
    expect(w.text()).toContain('query_collection')
    expect(w.text()).not.toContain('run_python')
  })

  it('外部自定义服务显示「外部服务」而不是空白/长说明', () => {
    const w = mount(McpServicesBlock, {
      props: {
        servers: [
          { name: 'check-manage', status: 'connected', tools: [
            { name: 'query_collection', description: '查', group: 'data-query', group_name: '数据查询' },
          ] },
          { name: 'my-custom-mcp', status: 'connected', tools: [] },
        ],
      },
    })
    const text = w.text()
    expect(text).toContain('my-custom-mcp')
    expect(text).toContain('外部服务')
    expect(text).not.toContain('无可用工具信息')
  })

  it('未知状态原样显示，空状态显示未知', () => {
    const w = mount(McpServicesBlock, {
      props: { servers: [{ name: 'x', status: 'weird', tools: [] }] },
    })
    expect(w.text()).toContain('weird')
    const empty = mount(McpServicesBlock, {
      props: { servers: [{ name: 'y', status: '', tools: [] }] },
    })
    expect(empty.text()).toContain('未知')
  })
})
