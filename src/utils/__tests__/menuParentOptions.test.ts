import { describe, it, expect } from 'vitest'
import { buildParentMenuOptions } from '../menuParentOptions'
import type { MenuItem } from '@/types'

function makeMenu(overrides: Partial<MenuItem> & { id: string; name: string; menuType: MenuItem['menuType'] }): MenuItem {
  return { order: 1, parentId: null, ...overrides }
}

function makeTree(): MenuItem[] {
  return [
    makeMenu({ id: 'sys', name: '系统设置', menuType: 'system', children: [
      makeMenu({ id: 'sys-child', name: '系统子菜单', menuType: 'data', parentId: 'sys' }),
    ] }),
    makeMenu({ id: 'ws-1', name: '工作空间A', menuType: 'workspace', children: [
      makeMenu({ id: 'proj-1', name: '项目A1', menuType: 'project', parentId: 'ws-1', children: [
        makeMenu({ id: 'data-1', name: '数据A1', menuType: 'data', parentId: 'proj-1' }),
      ] }),
      makeMenu({ id: 'proj-2', name: '项目A2', menuType: 'project', parentId: 'ws-1' }),
    ] }),
    makeMenu({ id: 'ws-2', name: '工作空间B', menuType: 'workspace', children: [
      makeMenu({ id: 'proj-3', name: '项目B1', menuType: 'project', parentId: 'ws-2' }),
    ] }),
    makeMenu({ id: 'root-data', name: '根目录数据菜单', menuType: 'data' }),
  ]
}

describe('buildParentMenuOptions', () => {
  it('数据菜单可选父级：下钻 workspace 收集所有 project（根目录数据菜单可改挂项目）', () => {
    const options = buildParentMenuOptions(makeTree(), 'data', {
      editingMenuId: 'root-data',
      currentParentType: null,
    })
    expect(options.map(o => o.value)).toEqual(['proj-1', 'proj-2', 'proj-3'])
    expect(options.map(o => o.label)).toEqual([
      '工作空间A / 项目A1',
      '工作空间A / 项目A2',
      '工作空间B / 项目B1',
    ])
  })

  it('数据菜单不把 workspace / system 当候选，且排除自身与子树', () => {
    const tree = makeTree()
    // data-1 自己不能当父级；系统菜单及其子菜单也不出现
    const options = buildParentMenuOptions(tree, 'data', {
      editingMenuId: 'data-1',
      currentParentType: 'project',
    })
    expect(options.map(o => o.value)).toEqual(['proj-1', 'proj-2', 'proj-3'])
    expect(options.some(o => o.value === 'data-1')).toBe(false)
    expect(options.some(o => o.value === 'sys' || o.value === 'sys-child')).toBe(false)
    expect(options.some(o => o.value === 'ws-1' || o.value === 'ws-2')).toBe(false)
  })

  it('错位挂在 workspace 下的数据菜单允许选 workspace 或 project 归位', () => {
    const options = buildParentMenuOptions(makeTree(), 'data', {
      editingMenuId: 'data-1',
      currentParentType: 'workspace',
    })
    expect(options.map(o => o.value)).toEqual(['ws-1', 'proj-1', 'proj-2', 'ws-2', 'proj-3'])
  })

  it('项目菜单只能选 workspace（不把 project 子菜单当候选）', () => {
    const options = buildParentMenuOptions(makeTree(), 'project', {
      editingMenuId: 'proj-1',
      currentParentType: 'workspace',
    })
    expect(options.map(o => o.value)).toEqual(['ws-1', 'ws-2'])
    expect(options.map(o => o.label)).toEqual(['工作空间A', '工作空间B'])
  })

  it('编辑 workspace 时排除自身及其项目子树', () => {
    const options = buildParentMenuOptions(makeTree(), 'project', {
      editingMenuId: 'ws-1',
      currentParentType: null,
    })
    expect(options.map(o => o.value)).toEqual(['ws-2'])
  })
})
