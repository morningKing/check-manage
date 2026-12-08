/**
 * 主布局组件
 *
 * 职责：
 * - 定义应用的整体布局结构（左侧导航 + 右侧内容）
 * - 管理侧边栏的折叠/展开
 * - 初始化应用数据
 *
 * 布局结构：
 * ┌─────────────────────────────────────┐
 * │  ┌──────┐  ┌─────────────────────┐  │
 * │  │      │  │                     │  │
 * │  │ Side │  │     Content         │  │
 * │  │ Menu │  │      Area           │  │
 * │  │      │  │                     │  │
 * │  └──────┘  └─────────────────────┘  │
 * └─────────────────────────────────────┘
 */
<template>
  <el-container class="app-layout" :class="{ 'focus-mode': appStore.focusMode, 'has-app-bg': !!systemConfigStore.backgroundObjectUrl }">
    <!-- 全站主题背景层（管理员在系统设置上传；pointer-events:none 纯装饰） -->
    <div
      v-if="systemConfigStore.backgroundObjectUrl"
      class="app-bg-layer"
      :style="{ backgroundImage: `url(${systemConfigStore.backgroundObjectUrl})` }"
    />
    <!-- 左侧导航区域 -->
    <el-aside :width="sidebarWidth + 'px'" class="app-aside">
      <SettingsSideMenu v-if="isSettingsShell" />
      <SideMenu v-else />
    </el-aside>

    <!-- 右侧内容区域 -->
    <el-container class="app-main">
      <!-- 顶部工具栏 -->
      <el-header class="app-header">
        <div class="header-left">
          <!-- 侧边栏折叠按钮：设置外壳下固定展开、不提供折叠入口 -->
          <el-button
            v-if="!isSettingsShell"
            :icon="sidebarCollapsed ? 'Expand' : 'Fold'"
            text
            @click="toggleSidebar"
            class="collapse-btn"
          />
          <!-- 面包屑导航 -->
          <el-breadcrumb separator="/">
            <el-breadcrumb-item :to="{ path: '/' }">首页</el-breadcrumb-item>
            <el-breadcrumb-item v-for="item in breadcrumbs" :key="item.path">
              {{ item.name }}
            </el-breadcrumb-item>
          </el-breadcrumb>
        </div>
        <div class="header-right">
          <el-button text class="ai-chat-btn" @click="router.push('/ai-chat')">
            <el-icon :size="18"><ChatDotRound /></el-icon>
            <span style="margin-left:4px">AI 助手</span>
          </el-button>
          <el-button text class="inbox-btn" title="我的待办" @click="router.push('/workflow/inbox')">
            <el-icon :size="18"><List /></el-icon>
          </el-button>
          <NotificationBell />
          <!-- 外观设置 -->
          <el-popover trigger="click" :width="280" placement="bottom-end">
            <template #reference>
              <el-button text class="setting-btn">
                <el-icon :size="18"><Setting /></el-icon>
              </el-button>
            </template>
            <div class="settings-panel">
              <div class="settings-title">外观设置</div>
              <!-- 主题 -->
              <div class="settings-row">
                <span class="settings-label">主题模式</span>
                <el-segmented
                  :model-value="appStore.themeMode"
                  :options="themeOptions"
                  @change="(v: any) => appStore.setThemeMode(v)"
                  size="small"
                />
              </div>
              <!-- 字体大小 -->
              <div class="settings-row">
                <span class="settings-label">字体大小</span>
                <el-segmented
                  :model-value="appStore.fontSize"
                  :options="fontSizeOptions"
                  @change="(v: any) => appStore.setFontSize(v)"
                  size="small"
                />
              </div>
              <!-- 紧凑模式 -->
              <div class="settings-row">
                <span class="settings-label">紧凑模式</span>
                <el-switch
                  :model-value="appStore.compactMode"
                  @change="(v: any) => appStore.setCompactMode(v)"
                />
              </div>
            </div>
          </el-popover>
          <el-dropdown @command="handleUserCommand">
            <span class="user-info">
              <el-icon><UserIcon /></el-icon>
              <span class="user-name">{{ authDisplayName }}</span>
              <el-tag size="small" :type="roleTagType">{{ roleLabel }}</el-tag>
              <el-icon class="el-icon--right"><ArrowDown /></el-icon>
            </span>
            <template #dropdown>
              <el-dropdown-menu>
                <el-dropdown-item command="password">修改密码</el-dropdown-item>
                <el-dropdown-item divided command="logout">退出登录</el-dropdown-item>
              </el-dropdown-menu>
            </template>
          </el-dropdown>
        </div>
      </el-header>

      <!-- 主内容区域 -->
      <el-main class="app-content">
        <el-alert
          v-if="importLockStore.systemLocked"
          class="import-lock-banner"
          type="warning"
          :closable="false"
          show-icon
          title="系统正在执行独占导入，所有数据页暂时只读"
        >
          <template #default>
            导入完成后自动恢复；只读拦截由后端强制执行。
            <el-link type="primary" underline="never" @click="router.push('/admin/bulk-import')">
              查看导入任务
            </el-link>
          </template>
        </el-alert>
        <ContentArea />
      </el-main>
    </el-container>

    <!-- 全局加载遮罩 -->
    <div v-if="globalLoading" class="global-loading">
      <el-icon class="loading-icon"><Loading /></el-icon>
      <span class="loading-text">{{ loadingText }}</span>
    </div>

    <!-- 修改密码对话框 -->
    <el-dialog v-model="passwordDialogVisible" title="修改密码" width="400px" :close-on-click-modal="false">
      <el-form label-width="80px">
        <el-form-item label="旧密码">
          <el-input v-model="passwordForm.oldPassword" type="password" show-password placeholder="请输入旧密码" />
        </el-form-item>
        <el-form-item label="新密码">
          <el-input v-model="passwordForm.newPassword" type="password" show-password placeholder="请输入新密码（至少6位）" />
        </el-form-item>
        <el-form-item label="确认密码">
          <el-input v-model="passwordForm.confirmPassword" type="password" show-password placeholder="请再次输入新密码" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="passwordDialogVisible = false">取消</el-button>
        <el-button type="primary" :loading="passwordLoading" @click="handleChangePassword">确定</el-button>
      </template>
    </el-dialog>

    <!-- 命令面板 -->
    <CommandPalette v-model:visible="showCommandPalette" />

    <!-- 四季彩蛋：Konami ↑↑↓↓ 唤出面板；粒子层全局覆盖（不拦截点击） -->
    <SeasonEffects :season="seasonSettings.season" :color="seasonSettings.color"
                   :opacity="seasonSettings.opacity" :density="seasonSettings.density" />
    <SeasonEffectsPanel v-if="seasonPanelOpen" :settings="seasonSettings"
                        @close="seasonPanelClose" />
  </el-container>
</template>

<script setup lang="ts">
/**
 * AppLayout 组件脚本
 *
 * 主要逻辑：
 * 1. 应用初始化（加载菜单和页面配置）
 * 2. 侧边栏状态管理
 * 3. 面包屑导航生成
 */
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { Loading, ArrowDown, User as UserIcon, Setting, ChatDotRound, List } from '@element-plus/icons-vue'
import { ElMessage } from 'element-plus'
import { useAppStore, useMenuStore, useAuthStore, useTabStore, useSystemConfigStore, useImportLockStore } from '@/stores'
import { ROLE_LABELS } from '@/types'
import { changePassword } from '@/api/auth'
import SideMenu from './SideMenu.vue'
import SettingsSideMenu from './SettingsSideMenu.vue'
import ContentArea from './ContentArea.vue'
import { NotificationBell, CommandPalette } from '@/components/common'
import SeasonEffects from '@/components/effects/SeasonEffects.vue'
import SeasonEffectsPanel from '@/components/effects/SeasonEffectsPanel.vue'
import { useSeasonEasterEgg } from '@/composables/useSeasonEasterEgg'

// ==================== Store ====================

const appStore = useAppStore()
const menuStore = useMenuStore()
const authStore = useAuthStore()
const tabStore = useTabStore()
const systemConfigStore = useSystemConfigStore()
const importLockStore = useImportLockStore()
const route = useRoute()
const router = useRouter()

// ==================== 外观设置选项 ====================

const themeOptions = [
  { label: '浅色', value: 'light' },
  { label: '深色', value: 'dark' },
  { label: '跟随系统', value: 'auto' },
]
const fontSizeOptions = [
  { label: '小', value: 'small' },
  { label: '默认', value: 'default' },
  { label: '大', value: 'large' },
]

// ==================== 计算属性 ====================

/**
 * 侧边栏是否折叠
 */
const sidebarCollapsed = computed(() => appStore.sidebarCollapsed)

/** 设置中心路由用独立外壳：设置侧边栏取代业务侧边栏 */
const isSettingsShell = computed(() => route.meta.shell === 'settings')

/**
 * 侧边栏宽度
 *
 * 设置外壳下固定用展开宽度（240，取自 app.ts::sidebarWidth 折叠态为假时的返回值），
 * 不跟随业务侧边栏的折叠状态。SettingsItem 没有 icon 字段，折叠后无法像业务侧边栏
 * 那样退化成纯图标 —— 若沿用 appStore.sidebarWidth，折叠态（持久化在
 * localStorage，撞过一次就永远撞）下容器缩到 64px，22 条设置标签会被挤压成
 * 每行一个字的竖排文本、不可读。
 */
const sidebarWidth = computed(() =>
  isSettingsShell.value ? 240 : appStore.sidebarWidth
)

/**
 * 全局加载状态
 */
const globalLoading = computed(() => appStore.globalLoading)

/**
 * 加载提示文本
 */
const loadingText = computed(() => appStore.loadingText)

/**
 * 面包屑导航数据
 *
 * 根据当前路由和菜单配置生成面包屑路径
 */
const breadcrumbs = computed(() => {
  if (isSettingsShell.value) {
    return [
      { name: '设置中心', path: '/admin' },
      { name: route.meta.title as string, path: route.path },
    ]
  }

  const currentMenu = menuStore.getMenuByPath(route.path)
  if (!currentMenu) return []

  const result: Array<{ name: string; path: string }> = []
  let menu = currentMenu

  // 向上遍历获取完整路径
  while (menu) {
    result.unshift({ name: menu.name, path: menu.path || '' })
    if (menu.parentId) {
      menu = menuStore.getMenuById(menu.parentId) as any
    } else {
      break
    }
  }

  return result
})

// ==================== 方法 ====================

/**
 * 认证相关显示名称
 */
const authDisplayName = computed(() => authStore.displayName)

/**
 * 角色标签
 */
const roleLabel = computed(() => {
  const role = authStore.userRole
  if (!role) return ''
  // 优先用后端附带的角色显示名（支持自定义角色），回退到内置标签，再回退到 slug
  return authStore.user?.roleName || ROLE_LABELS[role] || role
})

/**
 * 角色标签类型
 */
const roleTagType = computed(() => {
  switch (authStore.userRole) {
    case 'admin': return 'danger'
    case 'developer': return ''
    case 'guest': return 'info'
    default: return 'info'
  }
})

/**
 * 修改密码对话框
 */
const passwordDialogVisible = ref(false)
const passwordForm = ref({ oldPassword: '', newPassword: '', confirmPassword: '' })
const passwordLoading = ref(false)

/**
 * 命令面板可见性
 */
const showCommandPalette = ref(false)

// ==================== 四季彩蛋（Konami ↑↑↓↓） ====================

const { settings: seasonSettings, panelOpen: seasonPanelOpen, closePanel: seasonPanelClose } =
  useSeasonEasterEgg()

// ==================== AI 助手页默认收起主侧栏 ====================

/**
 * 进入 /ai-chat 时临时收起主侧栏（导航轨），离开时恢复进入前的状态。
 * 刻意走直接赋值、不调 setSidebarCollapsed——路由切换不写持久化，
 * 用户的全局侧栏偏好不被页面切换改写；刷新落在 /ai-chat 时同样收起
 * （见 onMounted），但仍不影响其它入口的默认展开。
 */
const AI_CHAT_PATH = '/ai-chat'
let savedSidebarCollapsed: boolean | null = null

watch(() => route.path, (path, oldPath) => {
  const entering = path === AI_CHAT_PATH && oldPath !== AI_CHAT_PATH
  const leaving = oldPath === AI_CHAT_PATH && path !== AI_CHAT_PATH
  if (entering) {
    savedSidebarCollapsed = appStore.sidebarCollapsed
    appStore.sidebarCollapsed = true
  } else if (leaving && savedSidebarCollapsed !== null) {
    appStore.sidebarCollapsed = savedSidebarCollapsed
    savedSidebarCollapsed = null
  }
})

/**
 * 全局键盘事件处理
 */
function handleGlobalKeydown(e: KeyboardEvent): void {
  // Ctrl+K 或 Cmd+K (Mac) 打开命令面板
  if ((e.ctrlKey || e.metaKey) && e.key === 'k') {
    e.preventDefault()
    showCommandPalette.value = true
  }
}

/**
 * 处理用户下拉命令
 */
function handleUserCommand(command: string): void {
  switch (command) {
    case 'logout':
      authStore.logout()
      router.push('/login')
      break
    case 'password':
      passwordForm.value = { oldPassword: '', newPassword: '', confirmPassword: '' }
      passwordDialogVisible.value = true
      break
  }
}

/**
 * 处理修改密码
 */
async function handleChangePassword(): Promise<void> {
  const { oldPassword, newPassword, confirmPassword } = passwordForm.value
  if (!oldPassword || !newPassword) {
    ElMessage.warning('请填写密码')
    return
  }
  if (newPassword.length < 6) {
    ElMessage.warning('新密码不能少于6个字符')
    return
  }
  if (newPassword !== confirmPassword) {
    ElMessage.warning('两次输入的密码不一致')
    return
  }
  passwordLoading.value = true
  try {
    await changePassword({ oldPassword, newPassword })
    ElMessage.success('密码修改成功')
    passwordDialogVisible.value = false
  } catch {
    // Error shown by interceptor
  } finally {
    passwordLoading.value = false
  }
}

/**
 * 切换侧边栏折叠状态
 */
function toggleSidebar(): void {
  appStore.toggleSidebar()
}

// ==================== 生命周期 ====================

/**
 * 组件挂载时初始化应用
 */
onMounted(async () => {
  // 全局快捷键必须先于下方异步初始化注册——否则 Ctrl+K 在 initialize 完成前是死键
  window.addEventListener('keydown', handleGlobalKeydown)
  // 服务端导入锁轮询（全站一份；数据页只读提示/全局横幅用）
  importLockStore.start()

  // 刷新落在 /ai-chat 时同样默认收起主侧栏（不写持久化；同时记下进入前的
  // 状态，离开时才有值可恢复——与路由 watcher 的 entering 分支对称）
  if (route.path === AI_CHAT_PATH) {
    savedSidebarCollapsed = appStore.sidebarCollapsed
    appStore.sidebarCollapsed = true
  }

  // 应用保存的主题设置
  appStore.applyTheme()

  // 先初始化系统配置（initializeApp 可能依赖系统名称）
  await systemConfigStore.initialize()

  await appStore.initializeApp()

  // 注册路由后置钩子，自动添加标签页
  router.afterEach((to) => {
    // 排除登录页等公开页面
    if (to.meta.public || to.path === '/login') return

    // 获取页面名称：优先从菜单获取，其次从 route.meta.title
    const menu = menuStore.getMenuByPath(to.path)
    const name = menu?.name || (to.meta.title as string) || '未命名页面'

    tabStore.addTab({
      path: to.path,
      name,
      icon: menu?.icon,
      closable: to.path !== '/home'
    })

    // 添加到最近访问记录
    if (to.path !== '/home') {
      tabStore.addRecentPage({
        path: to.path,
        name
      })
    }
  })

  // 首次加载时，为当前路由添加标签
  if (route.path !== '/login') {
    const menu = menuStore.getMenuByPath(route.path)
    const name = menu?.name || (route.meta.title as string) || '未命名页面'
    tabStore.addTab({
      path: route.path,
      name,
      icon: menu?.icon,
      closable: route.path !== '/home'
    })
  }
})

/**
 * 组件卸载时清理事件监听
 */
onUnmounted(() => {
  window.removeEventListener('keydown', handleGlobalKeydown)
  importLockStore.stop()
})
</script>

<style scoped lang="scss">
.import-lock-banner {
  margin-bottom: 12px;
}

.app-layout {
  height: 100vh;
  width: 100vw;
  overflow: hidden;
  position: relative;
}

/* 全站主题背景层：铺在内容区之下、导航/内容之上不成立——内容容器保持
   自身背景色（卡片可读），背景从内容区留白/透明缝隙透出 */
.app-bg-layer {
  position: fixed;
  inset: 0;
  background-size: cover;
  background-position: center;
  background-repeat: no-repeat;
  opacity: 0.32;
  pointer-events: none;
  z-index: 0;
}

/* 有背景时内容区底色转透明，背景从页面留白/卡片间隙透出 */
.app-layout.has-app-bg .app-content {
  background: transparent;
}

/* 有背景时主要面板转半透明 + 毛玻璃（color-mix 跟随明暗主题，保证可读性） */
.app-layout.has-app-bg .el-card {
  --el-card-bg-color: color-mix(in srgb, var(--el-bg-color) 74%, transparent);
  backdrop-filter: blur(3px);
}

.app-layout.has-app-bg .ai-chat {
  background-color: color-mix(in srgb, var(--el-bg-color) 74%, transparent);
  backdrop-filter: blur(3px);
}

.app-aside {
  background-color: var(--app-shell-bg);
  border-right: 1px solid var(--app-shell-border);
  transition: width 0.3s ease;
  overflow: hidden;
  position: relative;
  z-index: 1;
}

.app-main {
  display: flex;
  flex-direction: column;
  overflow: hidden;
  position: relative;
  z-index: 1;
}

.app-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  height: 60px;
  padding: 0 20px;
  background-color: var(--el-bg-color);
  border-bottom: 1px solid var(--el-border-color-lighter);

  .header-left {
    display: flex;
    align-items: center;
    gap: 16px;
  }

  .collapse-btn {
    font-size: 20px;
    color: var(--el-text-color-regular);

    &:hover {
      color: var(--el-color-primary);
    }
  }

  .header-right {
    display: flex;
    align-items: center;
    gap: 12px;

    .user-info {
      display: flex;
      align-items: center;
      gap: 8px;
      cursor: pointer;
      color: var(--el-text-color-regular);

      &:hover {
        color: var(--el-color-primary);
      }

      .user-name {
        font-size: 14px;
      }
    }
  }
}

.app-content {
  flex: 1;
  min-height: 0;
  padding: 20px;
  background-color: var(--el-bg-color-page);
  overflow: hidden;
}

/* 专注模式（智能写作编辑页）：隐头部、压缩内容区留白，正文接近满屏 */
.focus-mode .app-header {
  display: none;
}

.focus-mode .app-content {
  padding: 8px;
}

/* 全局加载遮罩 */
.global-loading {
  position: fixed;
  top: 0;
  left: 0;
  right: 0;
  bottom: 0;
  background-color: var(--el-mask-color);
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  z-index: 9999;

  .loading-icon {
    font-size: 48px;
    color: var(--el-color-primary);
    animation: rotate 1.5s linear infinite;
  }

  .loading-text {
    margin-top: 16px;
    font-size: 16px;
    color: var(--el-text-color-regular);
  }
}

@keyframes rotate {
  from {
    transform: rotate(0deg);
  }
  to {
    transform: rotate(360deg);
  }
}

.setting-btn {
  color: var(--el-text-color-regular);
  &:hover { color: var(--el-color-primary); }
}

// ==================== Dark mode ====================

:global(html.dark) {
  .app-aside { background-color: #1a1d23; border-right-color: #282c34; }
  .app-header { background-color: #1c1f26; }
}

// ==================== Compact mode ====================

:global(html.compact-mode) {
  .app-header {
    height: 48px;
    padding: 0 12px;
  }
  .app-content {
    padding: 12px;
  }
}
</style>

<!-- 设置面板样式（非 scoped） -->
<style lang="scss">
.settings-panel {
  .settings-title {
    font-size: 15px;
    font-weight: 600;
    margin-bottom: 16px;
    color: var(--el-text-color-primary);
  }
  .settings-row {
    display: flex;
    align-items: center;
    justify-content: space-between;
    margin-bottom: 14px;
    &:last-child { margin-bottom: 0; }
  }
  .settings-label {
    font-size: 13px;
    color: var(--el-text-color-regular);
  }
}
</style>
