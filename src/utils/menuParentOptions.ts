/**
 * 菜单管理「父级菜单」下拉候选项构建。
 *
 * 菜单元类型层级：workspace（一级）→ project（二级）→ data（三级）。
 * 候选列表必须遍历整棵树后再按目标类型筛选：project 可能嵌在 workspace
 * 下面，如果遍历时因为 workspace 自身不可选就提前 return，data 菜单的
 * 父级下拉会变成空列表（根目录下的数据菜单因此无法挂到项目下）。
 */
import type { MenuItem, MenuType } from '@/types'

export interface ParentMenuOption {
  value: string
  label: string
  disabled?: boolean
}

export interface ParentMenuOptionContext {
  /** 正在编辑的菜单 id（新增时为空）：排除自身及整个子树，避免形成环 */
  editingMenuId?: string | null
  /** 当前父级菜单类型：错位挂在 workspace 下的历史数据菜单允许选 workspace 归位 */
  currentParentType?: MenuType | null
}

export function buildParentMenuOptions(
  menus: MenuItem[],
  targetMenuType: MenuType,
  context: ParentMenuOptionContext = {}
): ParentMenuOption[] {
  const options: ParentMenuOption[] = []
  const { editingMenuId, currentParentType } = context

  // 标准层级：project → workspace，data → project。
  // 历史遗留：data 当前挂在 workspace 下时允许继续选 workspace/project 归位。
  const allowedParentTypes: MenuType[] =
    targetMenuType === 'project'
      ? ['workspace']
      : targetMenuType === 'data'
        ? currentParentType === 'workspace'
          ? ['workspace', 'project']
          : ['project']
        : []

  function walk(nodes: MenuItem[], prefix: string): void {
    for (const menu of nodes) {
      if (menu.menuType === 'system') continue
      if (editingMenuId && menu.id === editingMenuId) continue

      const label = prefix + menu.name
      if (allowedParentTypes.includes(menu.menuType)) {
        options.push({ value: menu.id, label })
      }

      // workspace/project 是容器节点：即使自身不可选，也要继续下钻找可选的子菜单
      if (
        menu.children?.length &&
        (menu.menuType === 'workspace' || menu.menuType === 'project')
      ) {
        walk(menu.children, label + ' / ')
      }
    }
  }

  walk(menus, '')
  return options
}
