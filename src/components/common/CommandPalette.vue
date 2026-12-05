/**
 * 命令面板组件
 *
 * 提供类似 VS Code Ctrl+P 的快速搜索功能：
 * - 快捷键唤起搜索面板
 * - 模糊搜索匹配菜单名称
 * - 显示最近访问记录
 * - 键盘导航支持
 */
<template>
  <Teleport to="body">
    <Transition name="fade">
      <div v-if="visible" class="command-palette-overlay" @click.self="handleClose">
        <div class="command-palette">
          <!-- 搜索输入框 -->
          <div class="search-header">
            <el-icon class="search-icon"><Search /></el-icon>
            <input
              ref="searchInputRef"
              v-model="searchQuery"
              type="text"
              class="search-input"
              placeholder="搜索菜单或设置页... (Ctrl+K)"
              @keydown="handleKeydown"
            />
            <el-button
              v-if="searchQuery"
              text
              size="small"
              class="clear-btn"
              @click="clearSearch"
            >
              <el-icon><Close /></el-icon>
            </el-button>
          </div>

          <!-- 结果区域 -->
          <div class="results-container" ref="resultsContainerRef">
            <!-- 最近访问 -->
            <div v-if="showRecentPages" class="result-section">
              <div class="section-header">
                <el-icon><Clock /></el-icon>
                <span>最近访问</span>
                <el-button
                  v-if="recentPages.length > 0"
                  text
                  size="small"
                  class="clear-recent-btn"
                  @click="handleClearRecent"
                >
                  清空
                </el-button>
              </div>
              <div class="result-list">
                <div
                  v-for="(page, index) in recentPages"
                  :key="page.path"
                  class="result-item"
                  :class="{ active: activeIndex === index }"
                  @click="handleSelectPage(page)"
                  @mouseenter="activeIndex = index"
                >
                  <el-icon class="item-icon"><Document /></el-icon>
                  <span class="item-name">{{ page.name }}</span>
                  <span class="item-path">{{ page.path }}</span>
                </div>
                <div v-if="recentPages.length === 0" class="empty-hint">
                  暂无最近访问记录
                </div>
              </div>
            </div>

            <!-- 搜索结果 -->
            <div v-if="searchQuery" class="result-section">
              <div class="section-header">
                <el-icon><Search /></el-icon>
                <span>搜索结果</span>
                <span v-if="filteredMenus.length > 0" class="result-count">
                  {{ filteredMenus.length }} 个结果
                </span>
              </div>
              <div class="result-list">
                <div
                  v-for="(menu, index) in filteredMenus"
                  :key="menu.id"
                  class="result-item"
                  :class="{ active: activeIndex === getSearchResultIndex(index) }"
                  @click="handleSelectMenu(menu)"
                  @mouseenter="activeIndex = getSearchResultIndex(index)"
                >
                  <el-icon class="item-icon"><Document /></el-icon>
                  <span class="item-name" v-html="highlightMatch(menu.name)"></span>
                  <span class="item-path">{{ menu.hint ? `${menu.hint} · ` : '' }}{{ menu.path }}</span>
                </div>
                <div v-if="filteredMenus.length === 0" class="empty-hint">
                  未找到匹配的菜单或设置页
                </div>
              </div>
            </div>
          </div>

          <!-- 底部提示 -->
          <div class="footer-hint">
            <span><kbd>↑</kbd> <kbd>↓</kbd> 选择</span>
            <span><kbd>Enter</kbd> 确认</span>
            <span><kbd>Esc</kbd> 关闭</span>
          </div>
        </div>
      </div>
    </Transition>
  </Teleport>
</template>

<script setup lang="ts">
import { ref, computed, watch, nextTick, onBeforeUnmount } from 'vue'
import { useRouter } from 'vue-router'
import { Search, Close, Clock, Document } from '@element-plus/icons-vue'
import { useAuthStore, useMenuStore, useTabStore } from '@/stores'
import type { MenuItem } from '@/types'
import type { RecentPage } from '@/stores/tab'
import { SETTINGS_GROUPS, canItem } from '@/views/admin/hub/settingsCatalog'

/** 命令面板的可搜索条目：动态菜单（含无 path 的父级分组）+ 设置中心页/页签 */
interface PaletteEntry {
  id: string
  name: string
  path: string
  /** 归属提示（设置分组名 / 菜单层级），仅展示 */
  hint?: string
  kind: 'menu' | 'settings'
  /** 搜索同义词（不参与展示）：口头叫法与页面正式名不一致时兜底命中 */
  keywords?: string
}

/**
 * 设置中心页/页签的搜索同义词。
 *
 * 用户常按业务叫法搜索（如「后台任务管理」），而页面正式名是「批量执行」
 * 「定时任务」等——只匹配名称会扑空。这里按条目 id 补充别名，仅参与匹配。
 */
const SETTINGS_KEYWORDS: Record<string, string> = {
  'settings:ai-execution': '后台任务 任务管理 后台作业 批处理 执行记录',
  'settings:ai-execution:batches': '后台任务 任务管理 批任务 批量跑',
  'settings:ai-execution:sessions': '后台任务 任务管理 会话记录 执行记录',
  'settings:ai-execution:orchestrations': '后台任务 任务管理 编排 工作流',
  'settings:ai-scan': '后台任务 任务管理 定时扫描 自动处理',
  'settings:bulk-import': '后台任务 导入任务 大文件 入库',
  'settings:etl': '后台任务 数据同步',
}

// ==================== Props & Emits ====================

const props = defineProps<{
  visible: boolean
}>()

const emit = defineEmits<{
  (e: 'update:visible', value: boolean): void
  (e: 'close'): void
}>()

// ==================== Stores ====================

const menuStore = useMenuStore()
const tabStore = useTabStore()
const auth = useAuthStore()
const router = useRouter()

// ==================== State ====================

const searchQuery = ref('')
const searchInputRef = ref<HTMLInputElement>()
const resultsContainerRef = ref<HTMLElement>()
const activeIndex = ref(0)

// ==================== Computed ====================

/** 最近访问的页面 */
const recentPages = computed(() => tabStore.recentPages)

/** 是否显示最近访问区域 */
const showRecentPages = computed(() => !searchQuery.value)

/**
 * 可搜索条目索引：动态菜单（含无 path 的父级分组/项目本身）+ 设置中心页与页签。
 *
 * 为什么不止 menuList：设置中心的 22 个功能页/页签是静态路由（settingsCatalog），
 * 不在动态菜单表里；父级分组（如「后台任务管理」这类只有子页的目录）也常常没有
 * 自己的 path。两者此前都搜不到，Ctrl+K 只能命中真正挂了 path 的数据页。
 */
const paletteEntries = computed<PaletteEntry[]>(() => {
  const rows = menuStore.menuList
  // parentId → 有序子节点（构建用于父级定位到首个可导航后代的索引）
  const byParent = new Map<string | null, MenuItem[]>()
  for (const m of rows) {
    const key = m.parentId ?? null
    if (!byParent.has(key)) byParent.set(key, [])
    byParent.get(key)!.push(m)
  }
  for (const arr of byParent.values()) {
    arr.sort((a, b) => (a.order ?? 0) - (b.order ?? 0))
  }
  /** 深度优先找首个有 path 的后代（无环保护） */
  const firstNavigablePath = (id: string, seen = new Set<string>()): string | null => {
    if (seen.has(id)) return null
    seen.add(id)
    for (const child of byParent.get(id) ?? []) {
      if (child.path) return child.path
      const found = firstNavigablePath(child.id, seen)
      if (found) return found
    }
    return null
  }

  const entries: PaletteEntry[] = []
  for (const menu of rows) {
    const path = menu.path || firstNavigablePath(menu.id)
    if (!path) continue
    entries.push({
      id: `menu:${menu.id}`,
      name: menu.name,
      path,
      hint: menu.path ? undefined : '分组',
      kind: 'menu',
    })
  }

  // 设置中心：条目 + 页签（均按当前用户权限过滤；tab 用 ?tab= 直达）
  for (const group of SETTINGS_GROUPS) {
    for (const item of group.items) {
      if (!canItem(item.perm, auth.can)) continue
      entries.push({
        id: `settings:${item.id}`,
        name: item.label,
        path: `/admin/${item.id}`,
        hint: group.label,
        kind: 'settings',
        keywords: SETTINGS_KEYWORDS[`settings:${item.id}`],
      })
      for (const tab of item.tabs ?? []) {
        if (!canItem(tab.perm, auth.can)) continue
        entries.push({
          id: `settings:${item.id}:${tab.id}`,
          name: tab.label,
          path: `/admin/${item.id}?tab=${tab.id}`,
          hint: item.label,
          kind: 'settings',
          keywords: SETTINGS_KEYWORDS[`settings:${item.id}:${tab.id}`],
        })
      }
    }
  }
  return entries
})

/** 过滤后的搜索结果（动态菜单 + 设置中心页） */
const filteredMenus = computed<PaletteEntry[]>(() => {
  if (!searchQuery.value) return []

  const query = searchQuery.value.toLowerCase().trim()
  return paletteEntries.value.filter(entry => {
    // 模糊匹配名称
    const nameMatch = entry.name.toLowerCase().includes(query)

    // 模糊匹配路径
    const pathMatch = entry.path.toLowerCase().includes(query)

    // 拼音首字母匹配（简单实现）
    const pinyinMatch = matchPinyinInitials(entry.name, query)

    // 同义词匹配（如「后台任务」→ 批量执行/定时任务/大文件导入）
    const keywordMatch = !!entry.keywords
      && entry.keywords.toLowerCase().includes(query)

    return nameMatch || pathMatch || pinyinMatch || keywordMatch
  })
})

/** 可选项总数 */
const totalOptions = computed(() => {
  if (searchQuery.value) {
    return filteredMenus.value.length
  }
  return recentPages.value.length
})

// ==================== Methods ====================

/**
 * 拼音首字母匹配
 *
 * 简单实现：将中文字符转换为拼音首字母
 */
function matchPinyinInitials(name: string, query: string): boolean {
  const initials = getPinyinInitials(name)
  return initials.toLowerCase().includes(query.toLowerCase())
}

/**
 * 获取拼音首字母
 *
 * 简单实现：使用常见汉字拼音映射
 */
function getPinyinInitials(text: string): string {
  const pinyinMap: Record<string, string> = {
    '巡': 'x', '检': 'j', '用': 'y', '例': 'l',
    '计': 'j', '划': 'h', '配': 'p', '置': 'z',
    '数': 's', '据': 'j', '管': 'g', '理': 'l',
    '系': 'x', '统': 't', '设': 's', '备': 'b',
    '人': 'r', '员': 'y', '角': 'j', '色': 's',
    '菜': 'c', '单': 'd', '页': 'y', '面': 'm',
    '首': 's', '登': 'd', '录': 'l',
    '模': 'm', '板': 'b', '报': 'b', '表': 'b',
    '日': 'r', '志': 'z', '份': 'f',
    '还': 'h', '原': 'y', '导': 'd', '出': 'c',
    '入': 'r', '删': 's', '除': 'c', '修': 'x',
    '改': 'g', '添': 't', '加': 'j', '查': 'c',
    '看': 'k', '编': 'b', '辑': 'j', '搜': 's',
    '索': 's', '筛': 's', '选': 'x',
    '测': 'c', '试': 's', '功': 'g', '能': 'n',
    '家': 'j', '庭': 't', '企': 'q', '业': 'y',
    '工': 'g', '作': 'z', '目': 'm', '标': 'b',
    '项': 'x', '务': 'w', '任': 'r',
    // 设置中心页/页签常用字（Ctrl+K 现在也搜设置中心）
    '批': 'b', '量': 'l', '执': 'z', '行': 'x', '时': 's', '定': 'd',
    '扫': 's', '描': 'm', '排': 'p', '型': 'x', '运': 'y', '维': 'w',
    '优': 'y', '化': 'h', '性': 'x', '门': 'm', '禁': 'j', '策': 'c',
    '略': 'l', '依': 'y', '赖': 'l', '记': 'j', '忆': 'y', '限': 'x',
    '权': 'q', '复': 'f', '厂': 'c', '审': 's', '会': 'h', '话': 'h',
    '密': 'm', '钥': 'y', '与': 'y', '中': 'z', '心': 'x', '联': 'l',
    '动': 'd', '规': 'g', '则': 'z', '校': 'j', '验': 'y', '大': 'd',
    '文': 'w', '件': 'j', '访': 'f', '客': 'k', '个': 'g', '周': 'z',
    '边': 'b', '支': 'z', '付': 'f', '接': 'j', '口': 'k'
  }

  let result = ''
  for (const char of text) {
    // 如果是字母，直接使用
    if (/[a-zA-Z]/.test(char)) {
      result += char.toLowerCase()
      continue
    }
    // 如果是中文，查找拼音首字母
    if (pinyinMap[char]) {
      result += pinyinMap[char]
    }
  }
  return result
}

/**
 * 高亮匹配文本
 */
function highlightMatch(text: string): string {
  if (!searchQuery.value) return text

  const query = searchQuery.value.toLowerCase()
  const lowerText = text.toLowerCase()
  const index = lowerText.indexOf(query)

  if (index === -1) return text

  const before = text.slice(0, index)
  const match = text.slice(index, index + query.length)
  const after = text.slice(index + query.length)

  return `${before}<mark class="highlight">${match}</mark>${after}`
}

/**
 * 获取搜索结果的索引（考虑最近访问区域）
 */
function getSearchResultIndex(index: number): number {
  return index
}

/**
 * 处理选择页面
 */
function handleSelectPage(page: RecentPage): void {
  router.push(page.path)
  handleClose()
}

/**
 * 处理选择菜单
 */
function handleSelectMenu(menu: PaletteEntry): void {
  if (menu.path) {
    router.push(menu.path)
    handleClose()
  }
}

/**
 * 清空搜索
 */
function clearSearch(): void {
  searchQuery.value = ''
  activeIndex.value = 0
}

/**
 * 清空最近访问记录
 */
function handleClearRecent(): void {
  tabStore.clearRecentPages()
}

/**
 * 关闭面板
 */
function handleClose(): void {
  emit('update:visible', false)
  emit('close')
  searchQuery.value = ''
  activeIndex.value = 0
}

/**
 * 键盘事件处理
 */
function handleKeydown(e: KeyboardEvent): void {
  switch (e.key) {
    case 'ArrowDown':
      e.preventDefault()
      activeIndex.value = Math.min(activeIndex.value + 1, totalOptions.value - 1)
      scrollToActive()
      break
    case 'ArrowUp':
      e.preventDefault()
      activeIndex.value = Math.max(activeIndex.value - 1, 0)
      scrollToActive()
      break
    case 'Enter':
      e.preventDefault()
      selectCurrentItem()
      break
    case 'Escape':
      e.preventDefault()
      handleClose()
      break
  }
}

/**
 * 选择当前高亮项
 */
function selectCurrentItem(): void {
  if (searchQuery.value) {
    const menu = filteredMenus.value[activeIndex.value]
    if (menu) {
      handleSelectMenu(menu)
    }
  } else {
    const page = recentPages.value[activeIndex.value]
    if (page) {
      handleSelectPage(page)
    }
  }
}

/**
 * 滚动到当前高亮项
 */
function scrollToActive(): void {
  nextTick(() => {
    const container = resultsContainerRef.value
    if (!container) return

    const activeEl = container.querySelector('.result-item.active') as HTMLElement
    if (activeEl) {
      activeEl.scrollIntoView({ block: 'nearest', behavior: 'smooth' })
    }
  })
}

// ==================== Watch ====================

/**
 * 监听搜索词变化，重置选中索引
 */
watch(searchQuery, () => {
  activeIndex.value = 0
})

/**
 * 监听可见性，确保 activeIndex 在有效范围内
 */
watch([searchQuery, filteredMenus, recentPages], () => {
  // 当搜索结果变化时，确保 activeIndex 在有效范围内
  if (activeIndex.value >= totalOptions.value) {
    activeIndex.value = Math.max(0, totalOptions.value - 1)
  }
})

/**
 * 面板打开期间的全局键盘接管（window 捕获阶段）：
 * - Escape：无论焦点在哪都关闭面板（关闭态下焦点可能已被页面其他输入框抢走，
 *   面板输入框上的 @keydown 兜不住），并拦断传播避免底层弹窗/页面快捷键同时响应。
 * - Ctrl/Cmd+K：重新聚焦面板输入框并拦断传播——否则页面级同名快捷键
 *   （如 AI 会话页聚焦会话搜索框）会把焦点从面板里抢走，且 visible 不变时
 *   自动聚焦 watcher 不会再触发，面板就「开着但输入不进去」。
 * 其余按键不拦截，输入框自身的 @keydown（方向键/Enter）正常工作。
 */
function onGlobalKeydown(e: KeyboardEvent): void {
  if (e.key === 'Escape') {
    e.preventDefault()
    e.stopPropagation()
    handleClose()
  } else if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k') {
    e.preventDefault()
    e.stopPropagation()
    nextTick(() => searchInputRef.value?.focus())
  }
}

/**
 * 监听 visible 变化：打开时挂全局键盘接管并自动聚焦输入框，关闭时摘除
 */
watch(() => props.visible, (newVal) => {
  if (newVal) {
    window.addEventListener('keydown', onGlobalKeydown, true)
    // 使用 nextTick 等待 DOM 渲染完成后再聚焦
    nextTick(() => {
      searchInputRef.value?.focus()
    })
  } else {
    window.removeEventListener('keydown', onGlobalKeydown, true)
  }
})

// ==================== Lifecycle ====================

onBeforeUnmount(() => {
  window.removeEventListener('keydown', onGlobalKeydown, true)
})
</script>

<style scoped lang="scss">
.command-palette-overlay {
  position: fixed;
  top: 0;
  left: 0;
  right: 0;
  bottom: 0;
  background-color: rgba(0, 0, 0, 0.5);
  display: flex;
  align-items: flex-start;
  justify-content: center;
  padding-top: 15vh;
  z-index: 9999;
}

.command-palette {
  width: 560px;
  max-height: 70vh;
  background-color: #fff;
  border-radius: 8px;
  box-shadow: 0 4px 24px rgba(0, 0, 0, 0.2);
  display: flex;
  flex-direction: column;
  overflow: hidden;
}

.search-header {
  display: flex;
  align-items: center;
  padding: 12px 16px;
  border-bottom: 1px solid #e4e7ed;
  gap: 12px;

  .search-icon {
    font-size: 20px;
    color: #909399;
  }

  .search-input {
    flex: 1;
    border: none;
    outline: none;
    font-size: 16px;
    color: #303133;

    &::placeholder {
      color: #c0c4cc;
    }
  }

  .clear-btn {
    padding: 4px;
  }
}

.results-container {
  flex: 1;
  overflow-y: auto;
  padding: 8px 0;
}

.result-section {
  &:not(:last-child) {
    border-bottom: 1px solid #e4e7ed;
    padding-bottom: 8px;
    margin-bottom: 8px;
  }
}

.section-header {
  display: flex;
  align-items: center;
  padding: 8px 16px;
  font-size: 12px;
  color: #909399;
  gap: 6px;

  .el-icon {
    font-size: 14px;
  }

  .result-count {
    margin-left: auto;
    color: #c0c4cc;
  }

  .clear-recent-btn {
    margin-left: auto;
    font-size: 12px;
    padding: 2px 6px;
  }
}

.result-list {
  padding: 0 8px;
}

.result-item {
  display: flex;
  align-items: center;
  padding: 10px 12px;
  border-radius: 6px;
  cursor: pointer;
  transition: background-color 0.15s;
  gap: 10px;

  &:hover,
  &.active {
    background-color: #f0f7ff;
  }

  &.active {
    background-color: #e6f0fa;
  }

  .item-icon {
    font-size: 18px;
    color: #909399;
  }

  .item-name {
    flex: 1;
    font-size: 14px;
    color: #303133;

    :deep(.highlight) {
      background-color: #ffc107;
      padding: 0 2px;
      border-radius: 2px;
      color: inherit;
    }
  }

  .item-path {
    font-size: 12px;
    color: #c0c4cc;
    max-width: 120px;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }
}

.empty-hint {
  padding: 20px;
  text-align: center;
  color: #c0c4cc;
  font-size: 14px;
}

.footer-hint {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 16px;
  padding: 10px 16px;
  border-top: 1px solid #e4e7ed;
  font-size: 12px;
  color: #909399;

  kbd {
    display: inline-block;
    padding: 2px 6px;
    background-color: #f5f7fa;
    border: 1px solid #e4e7ed;
    border-radius: 4px;
    font-family: inherit;
    font-size: 11px;
  }
}

/* Transition */
.fade-enter-active,
.fade-leave-active {
  transition: opacity 0.2s ease;

  .command-palette {
    transition: transform 0.2s ease, opacity 0.2s ease;
  }
}

.fade-enter-from,
.fade-leave-to {
  opacity: 0;

  .command-palette {
    transform: scale(0.95) translateY(-20px);
    opacity: 0;
  }
}
</style>