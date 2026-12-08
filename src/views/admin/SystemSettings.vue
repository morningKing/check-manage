/**
 * 系统设置管理页面
 *
 * 管理系统配置和首页区块
 * - Tab 1: 基本设置（系统名称、简称、Logo）
 * - Tab 2: 首页配置（区块管理、自由拖拽/缩放网格布局）
 */
<template>
  <div class="system-settings">
    <el-tabs v-model="activeTab" type="border-card" :before-leave="handleTabBeforeLeave">
      <!-- 基本设置 Tab -->
      <el-tab-pane label="基本设置" name="basic">
        <el-form
          ref="configFormRef"
          label-width="100px"
          class="settings-form"
          v-loading="loading"
        >
          <el-form-item label="系统名称" required>
            <el-input
              v-model="systemName"
              placeholder="用于首页标题、浏览器标题"
              maxlength="200"
              show-word-limit
            />
          </el-form-item>
          <el-form-item label="系统简称" required>
            <el-input
              v-model="systemShortName"
              placeholder="用于侧边栏Logo"
              maxlength="50"
              show-word-limit
            />
          </el-form-item>
          <el-form-item label="Logo图片">
            <el-input
              v-model="logoUrl"
              placeholder="可选，Logo URL"
              clearable
            />
            <div class="form-tip">
              Logo 图片 URL，如：https://example.com/logo.png
            </div>
          </el-form-item>

          <el-divider content-position="left">主题背景</el-divider>
          <el-form-item label="全站背景图">
            <div class="bg-upload-row">
              <div class="bg-preview" data-test="bg-preview">
                <img v-if="hasAppBackground" :src="previewSrc" alt="背景预览" />
                <span v-else class="bg-preview__empty">未设置背景</span>
              </div>
              <div class="bg-upload-actions">
                <el-upload
                  :show-file-list="false"
                  accept=".jpg,.jpeg,.png,.webp"
                  :http-request="onBgUpload"
                >
                  <el-button type="primary" size="small" :loading="bgUploading"
                             data-test="bg-upload">
                    {{ hasAppBackground ? '更换背景图' : '上传背景图' }}
                  </el-button>
                </el-upload>
                <el-button v-if="hasAppBackground" size="small" type="danger" plain
                           :loading="bgClearing" data-test="bg-clear"
                           @click="onBgClear">清除背景</el-button>
                <div class="form-tip">
                  支持 jpg / png / webp（≤15MB）。背景以低透明度铺满全站内容区，
                  立即对所有用户生效。
                </div>
              </div>
            </div>
          </el-form-item>

          <el-divider content-position="left">彩蛋音乐</el-divider>
          <el-form-item label="音乐文件">
            <div class="music-admin">
              <div class="music-admin__actions">
                <el-upload
                  :show-file-list="false"
                  accept=".mp3,.m4a,.aac,.ogg,.oga,.wav,.flac"
                  :http-request="onMusicUpload"
                >
                  <el-button type="primary" size="small" :loading="musicUploading"
                             data-test="music-upload">上传音乐</el-button>
                </el-upload>
                <div class="form-tip">
                  支持 mp3 / m4a / aac / ogg / wav / flac（≤50MB）。隐藏彩蛋面板
                  （任意页面按 ↑↑↓↓ 唤出）的「音乐」页签可顺序或随机播放，对所有
                  登录用户生效。
                </div>
              </div>
              <div v-if="musicTracks.length" class="music-admin__list" data-test="music-admin-list">
                <div v-for="t in musicTracks" :key="t.name" class="music-admin__item"
                     data-test="music-admin-item">
                  <span class="music-admin__name" :title="t.name">{{ t.name }}</span>
                  <span class="music-admin__size">{{ formatTrackSize(t.size) }}</span>
                  <el-button text type="danger" size="small"
                             :loading="musicDeleting === t.name"
                             data-test="music-admin-delete"
                             @click="onMusicDelete(t.name)">删除</el-button>
                </div>
              </div>
              <div v-else class="form-tip" data-test="music-admin-empty">
                {{ musicLoading ? '加载中…' : '暂无音乐' }}
              </div>
            </div>
          </el-form-item>

          <el-divider content-position="left">登录页文案</el-divider>
          <el-form-item label="登录页标题">
            <el-input
              v-model="loginTitle"
              placeholder="留空则使用系统名称"
              maxlength="200"
              show-word-limit
              clearable
            />
          </el-form-item>
          <el-form-item label="登录页副标题">
            <el-input
              v-model="loginSubtitle"
              type="textarea"
              :rows="2"
              placeholder="可选，欢迎语 / 提示，显示在标题下方"
              maxlength="300"
              show-word-limit
            />
          </el-form-item>
          <el-form-item label="登录页页脚">
            <el-input
              v-model="loginFooter"
              type="textarea"
              :rows="2"
              placeholder="可选，版权 / 备案等，显示在登录框底部"
              maxlength="500"
              show-word-limit
            />
          </el-form-item>

          <el-form-item>
            <el-button type="primary" :loading="saving" @click="handleSaveConfig">
              保存设置
            </el-button>
          </el-form-item>
        </el-form>
      </el-tab-pane>

      <!-- 首页配置 Tab -->
      <el-tab-pane label="首页配置" name="widgets">
        <div v-if="widgetsLoading" class="widgets-loading">
          <el-skeleton :rows="3" animated />
        </div>

        <div v-else-if="widgetsList.length === 0" class="widgets-empty">
          <el-empty description="暂无首页区块配置" />
        </div>

        <div v-else class="home-config-layout">
          <HomeBlockPalette @add-at-bottom="handleAddWidget" />

          <div class="home-config-main">
            <div class="layout-toolbar">
              <el-button
                type="success"
                :disabled="!layoutDirty"
                :loading="savingLayout"
                @click="handleSaveLayout"
              >
                <el-icon><Check /></el-icon>
                保存布局
              </el-button>
              <span v-if="layoutDirty" class="layout-dirty-hint">有未保存的修改</span>
            </div>

            <HomeLayoutEditor
              :widgets="widgetsList"
              @edit="handleEditWidget"
              @delete="handleDeleteWidget"
              @toggle="handleWidgetChange"
              @layout-change="handleLayoutChange"
              @create-at="handleCreateAt"
            />
          </div>
        </div>

        <WidgetEditDialog
          v-model="editDialogVisible"
          :widget="currentWidget"
          @save="handleSaveWidget"
        />
      </el-tab-pane>
      <el-tab-pane label="功能插件" name="plugins">
        <PluginToggleTable />
      </el-tab-pane>
    </el-tabs>
  </div>
</template>

<script setup lang="ts">
/**
 * SystemSettings 组件脚本
 *
 * 功能：
 * 1. 系统配置管理（名称、简称、Logo）
 * 2. 首页区块管理（增删改、自由拖拽/缩放网格布局）
 */
import { ref, computed, onMounted } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { Check } from '@element-plus/icons-vue'
import { useSystemConfigStore } from '@/stores'
import { uploadBackground, deleteBackground,
  listEasterEggMusic, uploadEasterEggMusic, deleteEasterEggMusic,
  type MusicTrack } from '@/api/systemConfig'
import WidgetEditDialog from './components/WidgetEditDialog.vue'
import HomeLayoutEditor from '@/components/admin/HomeLayoutEditor.vue'
import HomeBlockPalette from '@/components/admin/HomeBlockPalette.vue'
import PluginToggleTable from '@/components/admin/PluginToggleTable.vue'
import type { WidgetConfig, WidgetType, WidgetLayout, WidgetLayoutUpdateItem, CreatableWidgetType } from '@/types'

// ==================== Store ====================

const systemConfigStore = useSystemConfigStore()

// ==================== State ====================

const activeTab = ref('basic')
const loading = ref(false)
const saving = ref(false)
const widgetsLoading = ref(false)

// 系统配置表单
const systemName = ref('')
const systemShortName = ref('')
const logoUrl = ref('')
// 登录页文案
const loginTitle = ref('')
const loginSubtitle = ref('')
const loginFooter = ref('')

// ==================== 主题背景 ====================

const bgUploading = ref(false)
const bgClearing = ref(false)

/** 是否设置了背景（store 里生成过 objectURL 即已设置） */
const hasAppBackground = computed(() => !!systemConfigStore.backgroundObjectUrl)
const previewSrc = computed(() => systemConfigStore.backgroundObjectUrl)

async function onBgUpload(option: { file: File }) {
  bgUploading.value = true
  try {
    await uploadBackground(option.file)
    await systemConfigStore.refreshBackground()
    ElMessage.success('背景图已上传，全站生效')
  } catch (err: any) {
    ElMessage.error(err?.message || '上传失败')
  } finally {
    bgUploading.value = false
  }
}

async function onBgClear() {
  try {
    await ElMessageBox.confirm('确定清除全站背景图？清除后回到默认纯色背景。', '清除背景', {
      confirmButtonText: '清除',
      cancelButtonText: '取消',
      type: 'warning',
    })
  } catch {
    return
  }
  bgClearing.value = true
  try {
    await deleteBackground()
    await systemConfigStore.refreshBackground()
    ElMessage.success('背景图已清除')
  } catch (err: any) {
    ElMessage.error(err?.message || '清除失败')
  } finally {
    bgClearing.value = false
  }
}

// ==================== 彩蛋音乐 ====================

const MUSIC_EXTS = ['mp3', 'm4a', 'aac', 'ogg', 'oga', 'wav', 'flac']
const MUSIC_MAX_MB = 50
const musicTracks = ref<MusicTrack[]>([])
const musicLoading = ref(false)
const musicUploading = ref(false)
const musicDeleting = ref<string | null>(null)

async function loadMusicTracks() {
  musicLoading.value = true
  try {
    const resp = await listEasterEggMusic()
    musicTracks.value = resp.tracks || []
  } catch {
    // 列表加载失败不打断设置页主流程（全局拦截器已提示）
    musicTracks.value = []
  } finally {
    musicLoading.value = false
  }
}

function formatTrackSize(n: number): string {
  if (n >= 1024 * 1024) return `${(n / 1024 / 1024).toFixed(1)} MB`
  if (n >= 1024) return `${Math.round(n / 1024)} KB`
  return `${n} B`
}

async function onMusicUpload(option: { file: File }) {
  const ext = (option.file.name.split('.').pop() || '').toLowerCase()
  if (!MUSIC_EXTS.includes(ext)) {
    ElMessage.warning('仅支持 mp3 / m4a / aac / ogg / wav / flac 音频')
    return
  }
  if (option.file.size > MUSIC_MAX_MB * 1024 * 1024) {
    ElMessage.warning(`音频过大（上限 ${MUSIC_MAX_MB} MB）`)
    return
  }
  musicUploading.value = true
  try {
    await uploadEasterEggMusic(option.file)
    await loadMusicTracks()
    ElMessage.success('已上传，彩蛋面板「音乐」页签可播放')
  } catch (err: any) {
    ElMessage.error(err?.message || '上传失败')
  } finally {
    musicUploading.value = false
  }
}

async function onMusicDelete(name: string) {
  try {
    await ElMessageBox.confirm(`确定删除音乐「${name}」？`, '删除音乐', {
      confirmButtonText: '删除',
      cancelButtonText: '取消',
      type: 'warning',
    })
  } catch {
    return
  }
  musicDeleting.value = name
  try {
    await deleteEasterEggMusic(name)
    await loadMusicTracks()
    ElMessage.success('已删除')
  } catch (err: any) {
    ElMessage.error(err?.message || '删除失败')
  } finally {
    musicDeleting.value = null
  }
}

// 区块列表（网格编辑）
const widgetsList = ref<WidgetConfig[]>([])
const editDialogVisible = ref(false)
const currentWidget = ref<WidgetConfig | null>(null)
const pendingLayout = ref<WidgetLayoutUpdateItem[]>([])
const layoutDirty = ref(false)
const savingLayout = ref(false)

// ==================== 常量 ====================

const WIDGET_DEFAULT_TITLES: Record<string, string> = {
  welcome: '欢迎卡片',
  stats: '统计概览',
  'quick-links': '快捷入口',
  'system-info': '系统说明',
  'custom-markdown': 'Markdown区块',
  'data-card': '数据卡片',
  'quick-form': '快速录入',
  chart: '图表',
  todo: '我的待办',
  activity: '最近动态',
  announcement: '公告'
}

// ==================== 方法 ====================

function getDefaultTitle(type: WidgetType): string {
  return WIDGET_DEFAULT_TITLES[type] || type
}

// ==================== 事件处理 ====================

async function handleSaveConfig() {
  const name = (systemName.value || '').trim()
  const shortName = (systemShortName.value || '').trim()

  if (!name) {
    ElMessage.warning('系统名称不能为空')
    return
  }
  if (!shortName) {
    ElMessage.warning('系统简称不能为空')
    return
  }

  saving.value = true
  try {
    await systemConfigStore.updateConfig({
      systemName: name,
      systemShortName: shortName,
      logoUrl: (logoUrl.value || '').trim() || null,
      loginTitle: (loginTitle.value || '').trim() || null,
      loginSubtitle: (loginSubtitle.value || '').trim() || null,
      loginFooter: (loginFooter.value || '').trim() || null
    })
    ElMessage.success('保存成功')
  } catch {
    ElMessage.error('保存失败')
  } finally {
    saving.value = false
  }
}

function handleLayoutChange(items: WidgetLayoutUpdateItem[]) {
  pendingLayout.value = items
  layoutDirty.value = true
}

async function handleSaveLayout() {
  if (!layoutDirty.value) return
  savingLayout.value = true
  try {
    await systemConfigStore.updateLayout(pendingLayout.value)
    widgetsList.value = [...systemConfigStore.widgets]
    layoutDirty.value = false
    ElMessage.success('布局已保存')
  } catch {
    ElMessage.error('布局保存失败')
  } finally {
    savingLayout.value = false
  }
}

async function handleTabBeforeLeave(_activeName: string, oldActiveName: string): Promise<boolean> {
  if (oldActiveName === 'widgets' && layoutDirty.value) {
    try {
      await ElMessageBox.confirm('布局有未保存的修改，确定要离开吗？', '提示', { type: 'warning' })
      layoutDirty.value = false
      return true
    } catch {
      return false
    }
  }
  return true
}

async function handleWidgetChange(widget: WidgetConfig) {
  try {
    await systemConfigStore.updateWidgets([{ id: widget.id, enabled: widget.enabled }])
  } catch {
    ElMessage.error('更新失败')
    // 恢复原状态
    widget.enabled = !widget.enabled
  }
}

function handleEditWidget(widget: WidgetConfig) {
  currentWidget.value = widget
  editDialogVisible.value = true
}

async function handleSaveWidget(data: Partial<WidgetConfig>) {
  try {
    await systemConfigStore.updateWidgets([data])
    // 更新本地列表
    const idx = widgetsList.value.findIndex(w => w.id === data.id)
    if (idx >= 0) {
      widgetsList.value[idx] = { ...widgetsList.value[idx], ...data }
    }
    ElMessage.success('保存成功')
  } catch {
    ElMessage.error('保存失败')
  }
}

const WIDGET_DEFAULT_CONTENT: Record<string, Record<string, any>> = {
  'custom-markdown': { markdown: '' },
  'quick-form': { targetCollection: '', buttonLabel: '快速录入' },
  'data-card': { dataSource: { collection: '' }, displayType: 'count', calendarDateField: '' },
  chart: { collection: '', chartType: 'bar', groupField: '', limit: 20 },
  todo: { limit: 5 },
  activity: { limit: 8 },
  announcement: { title: '公告', body: '', level: 'info', closable: false },
}

/** 创建区块的公共逻辑；不传 layout 时后端按"追加到底部"处理（点击面板卡片走这条） */
async function createWidgetOfType(type: CreatableWidgetType, layout?: WidgetLayout) {
  const defaultContent = WIDGET_DEFAULT_CONTENT[type] || {}

  await systemConfigStore.createWidget({
    widgetType: type,
    title: getDefaultTitle(type),
    content: defaultContent,
    visibleRoles: ['admin', 'developer', 'guest'],
    ...(layout ? { layout } : {})
  })
  // 从 store 获取最新创建的 widget（store 已 push）
  const newWidget = systemConfigStore.widgets[systemConfigStore.widgets.length - 1]
  if (newWidget) {
    widgetsList.value.push(newWidget)
  }
}

async function handleAddWidget(type: CreatableWidgetType) {
  try {
    await createWidgetOfType(type)
    ElMessage.success('创建成功')
  } catch {
    ElMessage.error('创建失败')
  }
}

async function handleCreateAt(payload: { widgetType: CreatableWidgetType; x: number; y: number; w: number; h: number }) {
  try {
    await createWidgetOfType(payload.widgetType, { x: payload.x, y: payload.y, w: payload.w, h: payload.h })
    ElMessage.success('创建成功')
  } catch {
    ElMessage.error('创建失败')
  }
}

async function handleDeleteWidget(widget: WidgetConfig) {
  try {
    await ElMessageBox.confirm(
      `确定删除区块「${widget.title || getDefaultTitle(widget.widgetType)}」？`,
      '删除确认',
      { type: 'warning' }
    )
    await systemConfigStore.removeWidget(widget.id)
    widgetsList.value = widgetsList.value.filter(w => w.id !== widget.id)
    ElMessage.success('删除成功')
  } catch {
    // 用户取消或删除失败
  }
}

// ==================== 生命周期 ====================

onMounted(async () => {
  loading.value = true
  widgetsLoading.value = true

  try {
    await systemConfigStore.initialize()
    systemName.value = systemConfigStore.systemName || ''
    systemShortName.value = systemConfigStore.systemShortName || ''
    logoUrl.value = systemConfigStore.systemConfig?.logoUrl || ''
    loginTitle.value = systemConfigStore.systemConfig?.loginTitle || ''
    loginSubtitle.value = systemConfigStore.systemConfig?.loginSubtitle || ''
    loginFooter.value = systemConfigStore.systemConfig?.loginFooter || ''
    // 配置页需要全部区块（含未启用），否则取消勾选后刷新该区块会从列表消失、无法再启用
    await systemConfigStore.fetchWidgets(true)
    widgetsList.value = [...systemConfigStore.widgets].sort((a, b) => a.order - b.order)
  } catch {
    ElMessage.error('加载配置失败')
  } finally {
    loading.value = false
    widgetsLoading.value = false
  }
  // 彩蛋音乐列表：独立加载，失败不影响设置页主流程
  void loadMusicTracks()
})
</script>

<style scoped lang="scss">
.system-settings {
  padding: 0;
}

.settings-form {
  max-width: 500px;
}

.form-tip {
  font-size: 12px;
  color: var(--el-text-color-secondary);
  margin-top: 4px;
}

.widgets-toolbar {
  margin-bottom: 16px;
}

.home-config-layout {
  display: flex;
  gap: 16px;
  align-items: flex-start;
}

.home-config-main {
  flex: 1;
  min-width: 0;
}

.widgets-loading,
.widgets-empty {
  padding: 20px;
}

.layout-toolbar {
  display: flex;
  align-items: center;
  gap: 12px;
  margin-bottom: 16px;
}

.layout-dirty-hint {
  font-size: 12px;
  color: var(--el-color-warning);
}

/* 主题背景上传 */
.bg-upload-row {
  display: flex;
  gap: 16px;
  align-items: flex-start;
}

.bg-preview {
  width: 220px;
  height: 130px;
  border: 1px solid var(--el-border-color-lighter);
  border-radius: 8px;
  overflow: hidden;
  display: flex;
  align-items: center;
  justify-content: center;
  background: var(--el-fill-color-light);
  flex-shrink: 0;

  img {
    width: 100%;
    height: 100%;
    object-fit: cover;
    display: block;
  }
}

.bg-preview__empty {
  font-size: 12px;
  color: var(--el-text-color-secondary);
}

.bg-upload-actions {
  display: flex;
  flex-direction: column;
  gap: 10px;
  align-items: flex-start;

  .form-tip {
    font-size: 12px;
    color: var(--el-text-color-secondary);
    line-height: 1.5;
  }
}

/* 彩蛋音乐管理 */
.music-admin {
  display: flex;
  flex-direction: column;
  gap: 10px;
  width: 100%;
}

.music-admin__actions {
  display: flex;
  flex-direction: column;
  gap: 8px;
  align-items: flex-start;
}

.music-admin__list {
  width: 100%;
  max-height: 220px;
  overflow-y: auto;
  border: 1px solid var(--el-border-color-lighter);
  border-radius: 8px;
}

.music-admin__item {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 4px 10px;
  font-size: 13px;

  & + & {
    border-top: 1px solid var(--el-border-color-extra-light);
  }
}

.music-admin__name {
  flex: 1;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.music-admin__size {
  font-size: 12px;
  color: var(--el-text-color-secondary);
  flex-shrink: 0;
}
</style>