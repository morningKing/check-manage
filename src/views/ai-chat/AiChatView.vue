<script setup lang="ts">
import { ref, reactive, computed, onMounted, onUnmounted, onActivated, onDeactivated, nextTick, watch, defineAsyncComponent } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import {
  ElButton, ElInput, ElScrollbar, ElIcon, ElEmpty, ElMessageBox, ElMessage,
  ElDrawer, ElTag, ElDialog,
  ElDropdown, ElDropdownMenu, ElDropdownItem,
  ElSelect, ElOption, ElRadioGroup, ElRadioButton,
} from 'element-plus'
import {
  Plus, Top, EditPen, Close, Document, Loading, Picture,
  Refresh, ArrowRight, ArrowDown, Delete, Brush, Clock,
  Star, StarFilled,
  ChatDotRound, Tickets, Search, BellFilled, MuteNotification, WarningFilled, Link,
  Expand, Fold,
  DataAnalysis, FolderAdd,
  Folder, FolderOpened, Collection, Timer, Monitor, DataLine, Files, Aim,
  Lock, Unlock, Share,
} from '@element-plus/icons-vue'
import { Thinking } from 'vue-element-plus-x'
import 'vue-element-plus-x/styles/index.css'
import MarkdownView from '@/components/ai-chat/MarkdownView.vue'
import QuestionCard from '@/components/ai-chat/QuestionCard.vue'
import PermissionCard from '@/components/ai-chat/PermissionCard.vue'
import TodoListBlock from '@/components/ai-chat/TodoListBlock.vue'
import ContextStatusBar from '@/components/ai-chat/ContextStatusBar.vue'
import ModelPicker from '@/components/ai-chat/ModelPicker.vue'
import { parseTodos, buildTodoTrace, type TodoTraceItem } from '@/utils/todos'
import type { SubtaskTodoGroup } from '@/stores/aiChat'
import ArtifactPreview, { type ArtifactVersion } from '@/components/ai-chat/ArtifactPreview.vue'
import SessionRowActions from '@/components/ai-chat/SessionRowActions.vue'
import SessionTitle from '@/components/ai-chat/SessionTitle.vue'
import MessageBubble from '@/components/ai-chat/MessageBubble.vue'
import CommandPalette, { type PaletteItem } from '@/components/ai-chat/CommandPalette.vue'
import FileDiffView from '@/components/ai-chat/FileDiffView.vue'
import { findFrontendCommand, parseCommandLine, FRONTEND_COMMANDS } from '@/components/ai-chat/chat-commands'
import { splitArtifacts, sniffLang, artifactFilename, isImageFile, groupFilesByDir, type CodeSegment, type FileGroup } from '@/utils/artifacts'
import { activeAtToken, filterFileItems } from '@/utils/fileMentions'
import { copyText } from '@/utils/clipboard'
import { authParam } from '@/utils/request'
import { useAiChatStore } from '@/stores/aiChat'
import { useAiChatBatchesStore } from '@/stores/aiChatBatches'
import { useAuthStore } from '@/stores/auth'
import { getStorage, setStorage, STORAGE_KEYS } from '@/utils/storage'
import BatchGroup from '@/components/ai-chat/BatchGroup.vue'
import CreateBatchDialog from '@/components/ai-chat/CreateBatchDialog.vue'
import PromptTemplateManager from '@/components/ai-chat/PromptTemplateManager.vue'
import MemoryManager from '@/components/ai-chat/MemoryManager.vue'
import { downloadFileUrl, runScript, listModels, listAgents, getFileDiff, getFilePreview, expandChangeDir, getSubtaskMessages, searchSessions, getBatchOfSession, undoPreview, type AiMessage, type AiContentPart, type ChangedFile, type ModelInfo, type AgentInfo, type FileDiff, type AiSessionSearchHit, type AiFile, type SessionTurn } from '@/api/aiChat'
import SessionOutlinePanel from '@/components/ai-chat/SessionOutlinePanel.vue'
import { nearestUserTurnSeq, previewOfParts, lastUserTurnSeq } from '@/components/ai-chat/outlineUtils'
import { previewKind } from '@/utils/filePreview'
import { highlightHtml } from '@/utils/highlight'
import type { AiChatPromptTemplate } from '@/types/aiChatBatch'
import { useChatScroll, distanceFromBottom, SCROLL_BOTTOM_THRESHOLD } from '@/composables/useChatScroll'
import { useTurnNotify } from '@/composables/useTurnNotify'

// 懒加载：Word/Excel/PPT/PDF 预览用 @vue-office/*，跟 DynamicPage.vue 同样的
// 顾虑——避免这些重型库进这个页面的主 chunk。
const FilePreviewDialog = defineAsyncComponent(() => import('@/components/common/FilePreviewDialog.vue'))

const store = useAiChatStore()
const batches = useAiChatBatchesStore()
const authStore = useAuthStore()
// Must be captured synchronously in setup(): calling useRoute() inside the
// async onMounted callback (after an await) loses the setup context, inject()
// returns undefined and route.query throws — silently swallowed, leaving the
// view stuck on the empty state with no session opened (regression from 0e0babc).
const route = useRoute()
const router = useRouter()

const showCreateBatch = ref(false)
const showTemplateManager = ref(false)
const showMemoryManager = ref(false)

// Sidebar section collapse (会话/批任务/AI定时任务), persisted so a user's
// choice survives reload/re-login — mirrors app.ts's sidebarCollapsed pattern.
const collapsedSections = reactive(getStorage(STORAGE_KEYS.AI_CHAT_SIDEBAR_SECTIONS, {
  sessions: false, batches: false, scanBatches: false,
}))
function toggleSection(key: keyof typeof collapsedSections) {
  collapsedSections[key] = !collapsedSections[key]
  setStorage(STORAGE_KEYS.AI_CHAT_SIDEBAR_SECTIONS, collapsedSections)
}

// 侧栏宽度拖拽（缺口补齐体验项）：向右拖动手柄扩大导航栏宽度，
// 160–480px 之间可调并持久化，刷新/重登后保持。
const SIDEBAR_MIN = 160
const SIDEBAR_MAX = 480
const sidebarWidth = ref<number>(getStorage(STORAGE_KEYS.AI_CHAT_SIDEBAR_WIDTH, 240))
const sidebarResizing = ref(false)
// 侧栏整体显隐：进入视图默认隐藏（点击「AI 助手」入口 / 刷新 / 直达 URL 均成立）。
// 会话内手动展开/收起，不持久化——下次进入仍按默认隐藏。
const sidebarHidden = ref(true)
function onSidebarResizeStart(ev: MouseEvent) {
  ev.preventDefault()
  sidebarResizing.value = true
  const startX = ev.clientX
  const startW = sidebarWidth.value
  const onMove = (e: MouseEvent) => {
    const w = Math.min(SIDEBAR_MAX, Math.max(SIDEBAR_MIN, startW + (e.clientX - startX)))
    sidebarWidth.value = w
  }
  const onUp = () => {
    sidebarResizing.value = false
    setStorage(STORAGE_KEYS.AI_CHAT_SIDEBAR_WIDTH, sidebarWidth.value)
    window.removeEventListener('mousemove', onMove)
    window.removeEventListener('mouseup', onUp)
  }
  window.addEventListener('mousemove', onMove)
  window.addEventListener('mouseup', onUp)
}
// 批任务 vs AI定时任务：the batch itself carries scan_task_id (stamped by
// ai_scan_engine.run_task's create_batch call) when it was auto-generated by
// a scheduled scan, as opposed to a user hitting "新建" or the open API.
const regularBatches = computed(() => batches.items.filter(b => !b.scan_task_id))
const scanBatches = computed(() => batches.items.filter(b => !!b.scan_task_id))

// Composer model picker: list comes from OpenCode's /provider via the
// backend; selection is per-session and persisted in localStorage via
// the store's setSessionModel / hydrateSessionModel actions.
const models = ref<ModelInfo[]>([])
const modelsLoading = ref(false)
// 服务端配置的默认对话模型（水位线要拿它的 contextLimit 算百分比）。
const defaultModel = ref('')
async function fetchModels() {
  if (modelsLoading.value) return
  modelsLoading.value = true
  try {
    const r = await listModels()
    models.value = r.models
    defaultModel.value = r.default || ''
  } catch { /* surfaced by interceptor */ }
  finally { modelsLoading.value = false }
}
const composerModel = computed<string>({
  get: () => (activeId.value ? store.modelBySession[activeId.value] || '' : ''),
  set: (v) => { if (activeId.value) store.setSessionModel(activeId.value, v) },
})
// 推理档位（reasoning effort）选择：跟随当前生效模型（会话选择 > 默认模型）
// 的 variants；空串=模型默认档位。持久化语义与模型一致（按会话 localStorage）。
const composerVariant = computed<string>({
  get: () => (activeId.value ? store.variantBySession[activeId.value] || '' : ''),
  set: (v) => { if (activeId.value) store.setSessionVariant(activeId.value, v) },
})

// Composer agent picker: list from OpenCode's /agent via backend; selection is
// per-session and persisted via the store's setSessionAgent / hydrateSessionAgent.
const agents = ref<AgentInfo[]>([])
const agentsLoading = ref(false)
async function fetchAgents() {
  if (agentsLoading.value) return
  agentsLoading.value = true
  try {
    const r = await listAgents()
    agents.value = r.agents
    store.subagents = r.subagents
  } catch { /* surfaced by interceptor */ }
  finally { agentsLoading.value = false }
}
const composerAgent = computed<string>({
  get: () => (activeId.value ? store.agentBySession[activeId.value] || '' : ''),
  set: (v) => { if (activeId.value) store.setSessionAgent(activeId.value, v) },
})

// ---- 上下文水位线（F1）：当前生效模型（会话选择 > 服务端默认）及其窗口大小 ----
const activeUsage = computed(() => store.activeUsage)
const effectiveModel = computed(() => composerModel.value || defaultModel.value)
const modelInfo = computed(() => models.value.find((m) => m.id === effectiveModel.value))
const modelVariants = computed(() => modelInfo.value?.variants ?? [])
const contextLimit = computed(() => modelInfo.value?.contextLimit ?? null)
// 批子会话（多模型分配,2026-10-27）：显示该子任务实际执行的模型快照——
// 否则状态条永远是聊天输入框选的模型,页面上无法核对多模型派发结果
const childModel = computed(() =>
  batches.activeSessions.find((s) => s.id === activeId.value)?.model || '')
const modelLabel = computed(() => {
  const shown = childModel.value || effectiveModel.value
  const label = models.value.find((m) => m.id === shown)?.label
    || (shown ? shown.split('/').pop() || shown : '默认')
  const variant = childModel.value ? '' : composerVariant.value
  return variant ? `${label} · ${variant}` : label
})


const input = ref('')
const cursorPos = ref(0)
// 会话级输入草稿（切换会话/刷新不丢）。切换时同步保存旧会话、恢复新会话；
// 输入过程中 300ms 防抖落盘（关闭页面前最后一次编辑也不丢）。
const DRAFT_KEY = (sid: string) => `check-manage:ai-chat:draft:${sid}`
function readDraft(sid: string): string {
  try { return localStorage.getItem(DRAFT_KEY(sid)) || '' } catch { return '' }
}
function writeDraft(sid: string, text: string) {
  try {
    if (text.trim()) localStorage.setItem(DRAFT_KEY(sid), text)
    else localStorage.removeItem(DRAFT_KEY(sid))
  } catch { /* private mode etc. */ }
}
let _draftTimer: ReturnType<typeof setTimeout> | null = null
// 输入框当前所属会话。用它而不是 activeId.value 落盘：切换会话时输入 watch
// 与 activeId watch 的 flush 顺序不应成为草稿串会话的隐患。
let _inputSessionId: string | null = null
const composerInputEl = ref<InstanceType<typeof ElInput> | null>(null)
function syncCursor(e: Event) {
  const el = e.target as HTMLTextAreaElement
  cursorPos.value = el.selectionStart ?? input.value.length
}
// When the model changes programmatically (acceptItem / paste), try to read
// selectionStart from the underlying textarea after the DOM settles.
watch(input, async () => {
  await nextTick()
  const textarea = composerInputEl.value?.textarea
  if (textarea) cursorPos.value = textarea.selectionStart ?? input.value.length
})
const activeIndex = ref(0)
const fileInputEl = ref<HTMLInputElement | null>(null)
const scroller = ref<InstanceType<typeof ElScrollbar> | null>(null)

// ---- 流式智能滚动（F4）：贴底才自动跟随；上滑回看时不被打断，显示「回到底部」----
function getScrollEl(): HTMLElement | null {
  const inst = scroller.value as unknown as { wrapRef?: HTMLElement | { value?: HTMLElement } } | null
  const w = inst?.wrapRef
  if (!w) return null
  return w instanceof HTMLElement ? w : (w.value ?? null)
}
const {
  pinned: pinnedToBottom, unread: unreadCount,
  onScroll: onChatScroll, onNewMessage: onChatNewMessage,
  onStreamDelta: onChatStreamDelta, pinToBottom,
} = useChatScroll(getScrollEl)

const sessions = computed(() => store.sessions)
const activeId = computed(() => store.activeSessionId)

// 模型切换（或模型列表后到）时，若已存档位不属于新模型则清掉——避免把
// 上一个模型的档位发给不支持它的模型。必须放在 activeId 定义之后：watch
// 创建时会立即求值 source，composerModel 又依赖 activeId，提前定义会踩 TDZ。
watch([composerModel, modelInfo], () => {
  if (!modelInfo.value) return
  const v = composerVariant.value
  if (v && !modelVariants.value.includes(v)) composerVariant.value = ''
})

// ---- 加载更早消息（大数据量优化 §1.1）：服务端分页窗口 + before 游标向前翻页 ----
const olderLoading = ref(false)
async function loadOlder() {
  const id = activeId.value
  if (!id || olderLoading.value) return
  const el = getScrollEl()
  const prevHeight = el?.scrollHeight ?? 0
  const prevLen = messages.value?.length ?? 0
  olderLoading.value = true
  try {
    await store.loadOlderMessages(id)
    // 用户明确点了「加载更早」：新前置的历史整页放开渲染（与补偿逻辑配合
    // 视口停回原消息位置，不跳动）
    const added = (messages.value?.length ?? 0) - prevLen
    if (added > 0) visibleCount.value += added
    await nextTick()
    // 前置插入后把视口停回原消息位置，避免跳到别处
    if (el) el.scrollTop += el.scrollHeight - prevHeight
  } finally {
    olderLoading.value = false
  }
}

// ---- 可视区窗口渲染（会话加载卡顿优化）----
// 初始只挂载最近 REVEAL_INITIAL 条；用户上滚接近窗口顶部时由哨兵
// （IntersectionObserver）按 REVEAL_CHUNK 增量补渲染，并做滚动位置补偿
// （补渲染的内容都在视口上方，不加补偿视口内容会整体下移）。窗口从尾部
// 锚定：流式新消息天然在窗口内；「加载更早」前插时按增量扩大窗口。
// data-msg-idx 用全数组真实下标，大纲/执行轨迹定位与 scroll-spy 不受影响。
const REVEAL_INITIAL = 30
const REVEAL_CHUNK = 20
const visibleCount = ref(REVEAL_INITIAL)
const visibleMessages = computed(() => {
  const msgs = messages.value ?? []
  const from = Math.max(0, msgs.length - visibleCount.value)
  return msgs.slice(from).map((m, i) => ({ m, idx: from + i }))
})
watch(activeId, () => { visibleCount.value = REVEAL_INITIAL })

/** 定位兜底：目标消息还在未渲染区（下标 < 窗口起点）→ 先扩窗覆盖它。
 *  返回是否扩了窗（调用方需在 nextTick 后再找 DOM）。 */
function ensureMsgVisible(idx: number): boolean {
  const msgs = messages.value ?? []
  const from = Math.max(0, msgs.length - visibleCount.value)
  if (idx < 0 || idx >= from) return false
  visibleCount.value = Math.max(visibleCount.value, msgs.length - idx)
  return true
}

const revealSentinelRef = ref<HTMLElement | null>(null)
const sentinelVisible = computed(() => (messages.value?.length ?? 0) > visibleCount.value)
let revealInFlight = false
async function revealEarlier() {
  const msgs = messages.value ?? []
  if (revealInFlight || msgs.length <= visibleCount.value) return
  // 贴底（含刚打开会话尚未滚动）时不补渲染：IntersectionObserver 的首次
  // 上报可能早于 openSession 的 pinToBottom（此时视口还在内容顶部、哨兵
  // 必然相交），不设门会把初始窗口悄悄翻倍（E2E 实测 heads 15→25）。
  if (pinnedToBottom.value) return
  revealInFlight = true
  try {
    const wrap = getScrollEl()
    const prevHeight = wrap?.scrollHeight ?? 0
    const prevTop = wrap?.scrollTop ?? 0
    visibleCount.value = Math.min(msgs.length, visibleCount.value + REVEAL_CHUNK)
    await nextTick()
    // 补渲染的全在视口上方：抬高 scrollTop 抵消新增高度，视口内容不动
    if (wrap) wrap.scrollTop = prevTop + (wrap.scrollHeight - prevHeight)
  } finally {
    revealInFlight = false
  }
}
let revealObserver: IntersectionObserver | null = null
onMounted(() => {
  if (typeof IntersectionObserver === 'undefined') return  // 测试环境兜底
  revealObserver = new IntersectionObserver((entries) => {
    if (entries.some((e) => e.isIntersecting)) void revealEarlier()
  }, { root: getScrollEl(), rootMargin: '700px 0px 700px 0px' })
  // 初始哨兵可能先于本钩子挂载（pre-watch flush 早于 onMounted）——补挂
  if (revealSentinelRef.value) revealObserver.observe(revealSentinelRef.value)
})
onUnmounted(() => { revealObserver?.disconnect(); revealObserver = null })
// 哨兵元素随窗口全量露出而消失（v-if）：挂载/卸载都要重挂 observer
watch(revealSentinelRef, (el, _prev, onCleanup) => {
  const obs = revealObserver
  if (!obs || !el) return
  const target = el
  obs.observe(target)
  // 只对真实元素注册清理：哨兵卸载时 el 为 null，若无条件注册，
  // 下次 ref 变化/组件卸载会执行 unobserve(null) 抛 TypeError
  onCleanup(() => obs.unobserve(target))
})

// ---- F9 长任务完成：浏览器系统通知（切走/失焦时弹 OS Toast）+ 提示音 + Tab 角标 ----
const {
  supported: notifySupported,
  permission: notifyPermission,
  browserEnabled: notifyBrowserOn,
  canBrowserNotify,
  enableBrowserNotify,
  disableBrowserNotify,
  soundEnabled: notifySoundOn,
  toggleSound: toggleNotifySound,
  notifyTurnComplete,
} = useTurnNotify()

// 跟踪每个会话回合的起始时刻：streaming true→false 时算耗时，超阈值且页面在
// 后台则弹系统通知（站内铃铛通知由服务端另发，覆盖标签已关闭的场景）。
const turnStartBy: Record<string, number> = {}
watch(
  () => Object.entries(store.streaming).map(([id, v]) => `${id}:${v ? 1 : 0}`).join(','),
  () => {
    const flags = store.streaming as Record<string, boolean>
    const now = Date.now()
    for (const id of Object.keys(flags)) {
      if (flags[id]) {
        if (!turnStartBy[id]) turnStartBy[id] = now
      } else if (turnStartBy[id]) {
        const start = turnStartBy[id]
        delete turnStartBy[id]
        const title = sessions.value.find(s => s.id === id)?.title || '新会话'
        notifyTurnComplete(title, now - start, () => {
          if (activeId.value !== id) void store.openSession(id)
        })
      }
    }
  },
)

async function onToggleBrowserNotify() {
  if (notifyBrowserOn.value) {
    disableBrowserNotify()
  } else {
    const result = await enableBrowserNotify()
    if (result === 'denied') ElMessage.warning('浏览器通知权限被拒绝，请到浏览器站点设置中开启')
    else if (result === 'granted') ElMessage.success('已开启长任务完成通知')
  }
}

// ---- 会话搜索（F6）：按标题/文件名/消息内容全文检索，debounce 300ms ----
// 搜索范围（批任务搜索 Spec §4.2）：空 = 全部普通会话（现有行为不变）；
// 设置 batchId 后仅搜索该批任务下的子会话（全部运行状态）。
const sessionQuery = ref('')
const sessionSearchBatchId = ref('')
const sessionSearchBatchName = ref('')
const sessionHits = ref<AiSessionSearchHit[]>([])
const sessionSearching = ref(false)
const sessionSearchEl = ref<InstanceType<typeof ElInput> | null>(null)
let _sessionSearchTimer: ReturnType<typeof setTimeout> | null = null

const sessionSearchMode = computed(() => sessionQuery.value.trim().length > 0)
const sessionSearchPlaceholder = computed(() => (sessionSearchBatchId.value
  ? `在“${sessionSearchBatchName.value || '批任务'}”中搜索会话标题、文件名或内容`
  : '搜索会话、批任务名称、文件名或内容…'))

function setSearchScope(batchId: string, batchName: string) {
  sessionSearchBatchId.value = batchId
  sessionSearchBatchName.value = batchName
  // 范围变化立即重搜（关键词已有时），避免展示与新范围不符的旧结果
  if (sessionQuery.value.trim()) runSessionSearch()
}

function clearSearchScope() {
  if (!sessionSearchBatchId.value) return
  sessionSearchBatchId.value = ''
  sessionSearchBatchName.value = ''
  if (sessionQuery.value.trim()) runSessionSearch()
}

/** BatchGroup 的「搜索本批任务」入口：设置范围 + 聚焦搜索框（Spec §4.1） */
function searchInBatch(batchId: string, batchName: string) {
  setSearchScope(batchId, batchName)
  sessionSearchEl.value?.focus()
}

async function runSessionSearch() {
  const q = sessionQuery.value.trim()
  if (!q) { sessionHits.value = []; sessionSearching.value = false; return }
  const scopeId = sessionSearchBatchId.value
  sessionSearching.value = true
  try {
    const { sessions: hits } = await searchSessions(q, {
      batchId: scopeId || undefined,
    })
    // 请求返回时若查询/范围已被清空/改变则丢弃，避免旧结果覆盖新查询
    if (sessionQuery.value.trim() === q && sessionSearchBatchId.value === scopeId) {
      sessionHits.value = hits
    }
  } catch {
    if (sessionQuery.value.trim() === q && sessionSearchBatchId.value === scopeId) {
      sessionHits.value = []
    }
  } finally {
    if (sessionQuery.value.trim() === q && sessionSearchBatchId.value === scopeId) {
      sessionSearching.value = false
    }
  }
}

function onSessionSearchInput() {
  if (_sessionSearchTimer) clearTimeout(_sessionSearchTimer)
  _sessionSearchTimer = setTimeout(runSessionSearch, 300)
}

function clearSessionSearch() {
  sessionQuery.value = ''
  sessionHits.value = []
  sessionSearching.value = false
  sessionSearchBatchId.value = ''
  sessionSearchBatchName.value = ''
}

const BATCH_MATCH_FIELD_LABEL: Record<string, string> = {
  title: '标题', file: '输入文件', preview: '最近消息', content: '消息内容',
}
// 会话/批任务共用的状态文案（全量搜索的批任务本体命中会带 partial）
const BATCH_CHILD_STATUS_LABEL: Record<string, string> = {
  pending: '待运行', running: '正在运行', paused: '已暂停',
  completed: '已完成', failed: '失败', cancelled: '已中断',
  active: '进行中', closed: '已关闭', partial: '部分完成',
}

async function selectSearchHit(h: AiSessionSearchHit) {
  // 批任务本体命中（全量搜索按名称命中）：展开该批任务分组（selectBatch
  // 落 activeBatch → BatchGroup expanded）。与普通会话点击一致，打开后清
  // 搜索回到列表视图。
  if (h.hitType === 'batch') {
    try {
      await batches.ensureBatchInList(h.id)
      await batches.selectBatch(h.id)
      clearSessionSearch()
    } catch { ElMessage.error('打开批任务失败') }
    return
  }
  // 批任务子会话：加载所属批次 → 展开分组 → 打开子会话（Spec §4.4）。
  // 保留搜索条件，允许返回结果继续查看其余命中。
  if (h.isBatchChild && h.batchId) {
    try {
      await batches.ensureBatchInList(h.batchId)
      await batches.selectBatch(h.batchId)
      await selectBatchChild(h.id)
      if (h.messageId) await jumpToMessage(h.id, h.messageId, h.seq ?? null)
    } catch { ElMessage.error('打开批任务子会话失败') }
    return
  }
  clearSessionSearch()
  await selectSession(h.id)
  if (h.messageId) await jumpToMessage(h.id, h.messageId, h.seq ?? null)
}

// 关键词高亮（先转义再包 <mark>，XSS 安全）
function hl(text: string): string {
  return highlightHtml(text || '', sessionQuery.value)
}
// 注：Ctrl/Cmd+K 归全局命令面板（AppLayout）所有，本页不再监听——
// 此前的「聚焦会话搜索」监听与面板抢同一个键，弹窗打开时二次按键会把焦点
// 拽到会话搜索框且 Esc 只绑在面板输入框上，造成弹窗无法输入、无法关闭。
const palette = computed<PaletteItem[]>(() => {
  const raw = input.value.trimStart()
  if (!raw.startsWith('/')) return []
  const afterSlash = raw.slice(1)
  // The palette only helps pick a command NAME. Once a space follows it (typing
  // args, or right after accepting a command — acceptItem appends a space), close
  // so Enter sends/runs instead of re-accepting the highlighted item.
  if (afterSlash.includes(' ')) return []
  const q = afterSlash.toLowerCase()
  const sid = activeId.value
  const cached = sid ? store.paletteItems[sid] : undefined
  const builtin: PaletteItem[] = FRONTEND_COMMANDS.map((c) => ({ kind: 'builtin', name: c.name, description: c.description }))
  const commands: PaletteItem[] = (cached?.commands ?? []).map((c) => ({ kind: 'command', name: c.name, description: c.description }))
  const skills: PaletteItem[] = (cached?.skills ?? []).map((s) => ({ kind: 'skill', name: s.name, description: s.description }))
  return [...builtin, ...commands, ...skills].filter((it) => !q || it.name.toLowerCase().includes(q))
})
// ---- F2 @-mention 文件：当前会话工作区文件（uploads + outputs/根目录 +
// mentionChips——搜索采纳、loadFiles 全集之外的仓库文件），用于补全列表
// 本地回退与用户气泡里的可点击文件 chip。注意不改动 outputs 本身（抽屉数据源）。 ----
const mentionFiles = computed<AiFile[]>(() => [...store.activeUploads, ...store.activeOutputs, ...store.activeMentionChips])
const FILE_DIR_LABEL: Record<string, string> = { uploads: '上传文件', outputs: '产出', workspace: '工作区' }
function fileItemDesc(f: AiFile): string {
  const dir = FILE_DIR_LABEL[f.dir] ?? '文件'
  return f.size != null ? `${dir} · ${(f.size / 1024).toFixed(1)} KB` : dir
}
const mentionToken = computed(() => activeAtToken(input.value, cursorPos.value))
const mentionPalette = computed<PaletteItem[]>(() => {
  const tok = mentionToken.value
  if (!tok) return []
  const q = tok.query
  const agentItems: PaletteItem[] = store.subagents
    .filter((a) => !q || a.name.toLowerCase().includes(q.toLowerCase()))
    .map((a) => ({ kind: 'agent', name: a.name, description: a.description }))
  // 服务端搜索（含克隆仓库文件——loadFiles 的扫描整棵跳过嵌套 git 仓库）在
  // query 匹配时优先；在途/未命中回退本地过滤，不白屏。
  const ms = store.activeMentionSearch
  const fileSource: AiFile[] = ms && ms.query === q ? ms.files : filterFileItems(mentionFiles.value, q)
  const fileItems: PaletteItem[] = fileSource
    .map((f) => ({ kind: 'file', name: f.path, description: fileItemDesc(f), file: f }))
  // agents first, then files — CommandPalette inserts a group header per kind
  return [...agentItems, ...fileItems]
})
// mention token present → show mention palette; otherwise the `/` command palette
const activePalette = computed<PaletteItem[]>(() => (mentionToken.value ? mentionPalette.value : palette.value))
const paletteOpen = computed(() => activePalette.value.length > 0)
watch(activePalette, () => { activeIndex.value = 0 })
// 首次在会话里唤起 @ 补全时懒加载工作区文件（openSession 已加载，这里给新建会话/
// 尚未触发加载的场景兜底；失败不影响输入）。
// 服务端文件搜索防抖 250ms 触发：本地过滤即时先显示，结果到达后整组替换
// （store 侧按 seq 丢弃过期响应，这里只需清掉尚未触发的定时器）。
let mentionSearchTimer: ReturnType<typeof setTimeout> | null = null
watch(mentionToken, (tok) => {
  if (mentionSearchTimer) { clearTimeout(mentionSearchTimer); mentionSearchTimer = null }
  if (tok && activeId.value) {
    const sid = activeId.value
    const q = tok.query
    mentionSearchTimer = setTimeout(() => {
      mentionSearchTimer = null
      store.searchMentionFiles(sid, q)
    }, 250)
  }
  if (tok && activeId.value && mentionFiles.value.length === 0) {
    store.loadFiles(activeId.value).catch(() => { /* non-fatal */ })
  }
})
onUnmounted(() => { if (mentionSearchTimer) clearTimeout(mentionSearchTimer) })
const messages = computed(() => store.activeMessages)
// 轨迹分析会话分组（侧栏「会话」下独立折叠组，默认收起）
const analysisSessions = computed(() => store.analysisSessions)
// 自定义分组：未分组会话 = group_id 为空的普通会话
const ungroupedSessions = computed(() => store.groupedSessions(null))
// 侧栏大列表窗口化：未分组与各自定义分组默认各渲染前 SIDEBAR_PAGE_SIZE 条，
// 「显示更多」按页放大。生产/长跑库可能有数百条近期会话，全量挂载 DOM（每行
// 含 SessionRowActions 的 dropdown 等）会长时间占住主线程；当前打开的会话
// 通过 ensureActiveSessionVisible 自动扩窗，永远在可见窗口内。
const SIDEBAR_PAGE_SIZE = 60
const sessionLimit = ref(SIDEBAR_PAGE_SIZE)
const groupLimits = reactive<Record<string, number>>({})
const visibleUngroupedSessions = computed(() =>
  ungroupedSessions.value.slice(0, sessionLimit.value))
const hiddenUngroupedCount = computed(() =>
  Math.max(0, ungroupedSessions.value.length - visibleUngroupedSessions.value.length))
function groupVisibleLimit(gid: string) {
  return groupLimits[gid] ?? SIDEBAR_PAGE_SIZE
}
function visibleGroupSessions(gid: string) {
  return store.groupedSessions(gid).slice(0, groupVisibleLimit(gid))
}
function hiddenGroupCount(gid: string) {
  return Math.max(0, store.groupedSessions(gid).length - groupVisibleLimit(gid))
}
function showMoreSessions() { sessionLimit.value += SIDEBAR_PAGE_SIZE }
function showMoreGroup(gid: string) {
  groupLimits[gid] = groupVisibleLimit(gid) + SIDEBAR_PAGE_SIZE
}
function ensureActiveSessionVisible(id: string | null) {
  if (!id) return
  const ui = ungroupedSessions.value.findIndex(s => s.id === id)
  if (ui >= sessionLimit.value) sessionLimit.value = ui + 1
  for (const g of store.groups) {
    const idx = store.groupedSessions(g.id).findIndex(s => s.id === id)
    if (idx >= 0) {
      const limit = groupVisibleLimit(g.id)
      if (idx >= limit) groupLimits[g.id] = idx + 1
    }
  }
}
watch(
  [activeId, () => store.sessions, () => store.groups],
  () => ensureActiveSessionVisible(activeId.value),
  { immediate: true },
)
// 历史会话系统折叠区：非置顶且超过闲置阈值（服务端判定，默认收起、状态本地记忆）
const historicalSessions = computed(() => store.historicalSessions)
const historyCollapsed = ref(
  getStorage('check-manage:ai-chat:history-collapsed', true))
watch(historyCollapsed, v => setStorage('check-manage:ai-chat:history-collapsed', v))
const customGroupCollapsed = ref<Record<string, boolean>>(
  getStorage('check-manage:ai-chat:cgroup-collapsed', {}))
watch(customGroupCollapsed, v =>
  setStorage('check-manage:ai-chat:cgroup-collapsed', v), { deep: true })
function isCustomGroupCollapsed(gid: string) {
  return customGroupCollapsed.value[gid] ?? false  // 自定义分组默认展开
}
function toggleCustomGroup(gid: string) {
  customGroupCollapsed.value[gid] = !isCustomGroupCollapsed(gid)
}
// ── 分组新建/重命名对话框（含图标选择） ─────────────────────────────────
const GROUP_ICON_CHOICES: Array<{ name: string; comp: typeof Folder }> = [
  { name: 'Folder', comp: Folder },
  { name: 'FolderOpened', comp: FolderOpened },
  { name: 'Collection', comp: Collection },
  { name: 'Tickets', comp: Tickets },
  { name: 'Timer', comp: Timer },
  { name: 'Monitor', comp: Monitor },
  { name: 'DataLine', comp: DataLine },
  { name: 'Files', comp: Files },
  { name: 'Aim', comp: Aim },
  { name: 'ChatDotRound', comp: ChatDotRound },
]
const groupDialog = reactive({
  visible: false,
  mode: 'create' as 'create' | 'rename',
  id: '',
  name: '',
  icon: 'Folder',
  /** create 模式下若带值，创建成功后把该会话移入新分组（移动流程的「＋ 新建分组…」） */
  moveSessionId: '' as string,
})
function groupIconComp(name?: string): typeof Folder {
  return GROUP_ICON_CHOICES.find(c => c.name === (name || 'Folder'))?.comp || Folder
}
function openCreateGroup(moveSessionId = '') {
  groupDialog.mode = 'create'
  groupDialog.id = ''
  groupDialog.name = ''
  groupDialog.icon = 'Folder'
  groupDialog.moveSessionId = moveSessionId
  groupDialog.visible = true
}
function openRenameGroup(g: { id: string; name: string; icon?: string }) {
  groupDialog.mode = 'rename'
  groupDialog.id = g.id
  groupDialog.name = g.name
  groupDialog.icon = g.icon || 'Folder'
  groupDialog.moveSessionId = ''
  groupDialog.visible = true
}
async function submitGroupDialog() {
  const name = groupDialog.name.trim()
  if (!name || name.length > 50) {
    ElMessage.warning('名称必填且不超过 50 字')
    return
  }
  try {
    if (groupDialog.mode === 'create') {
      const g = await store.createGroup(name, groupDialog.icon)
      if (groupDialog.moveSessionId) await store.moveSession(groupDialog.moveSessionId, g.id)
      ElMessage.success(groupDialog.moveSessionId ? '分组已创建并移入' : '分组已创建，可通过会话行「移动到分组」归档')
    } else {
      await store.renameGroup(groupDialog.id, name, groupDialog.icon)
      ElMessage.success('分组已更新')
    }
    groupDialog.visible = false
  } catch (e: any) {
    ElMessage.error(e?.response?.data?.error || '保存失败')
  }
}
async function deleteGroup(g: { id: string; name: string }) {
  try {
    await ElMessageBox.confirm(
      `删除分组「${g.name}」？组内会话会回到未分组，会话本身不会被删除。`,
      '删除分组', { type: 'warning', confirmButtonText: '删除' })
  } catch { return }
  try {
    await store.deleteGroup(g.id)
    ElMessage.success('分组已删除')
  } catch { ElMessage.error('删除失败') }
}
// 会话移动到分组：下拉菜单点选（分组/未分组/新建），不再用输入序号的方式。
// command='__new' 时带上传入会话 id，建组成功后自动移入（见 groupDialog.moveSessionId）。
async function onMoveCommand(cmd: string | number | object, s: { id: string; title?: string }) {
  const key = String(cmd)
  if (key === '__new') { openCreateGroup(s.id); return }
  if (key === '__ungrouped') {
    await store.moveSession(s.id, null)
    ElMessage.success('已移回未分组')
    return
  }
  const g = store.groups.find(x => x.id === key)
  if (!g) return
  await store.moveSession(s.id, g.id)
  ElMessage.success(`已移动到「${g.name}」`)
}
// 置顶/取消置顶：只影响侧栏排序（置顶区展示），不改分组归属
async function togglePin(s: { id: string }) {
  const pinnedNow = !!store.sessionPinnedAt[s.id]
  try {
    await store.pinSession(s.id, !pinnedNow)
    ElMessage.success(pinnedNow ? '已取消置顶' : '已置顶')
  } catch (e: any) {
    ElMessage.error(e?.response?.data?.error || '操作失败')
  }
}
// 导出会话 Markdown：真实链接直接下载（后端 text/markdown 附件，authParam 带鉴权）
function exportSessionMarkdown(s: { id: string; title?: string }) {
  const a = document.createElement('a')
  a.href = `/api/ai/chat/sessions/${s.id}/export.md${authParam('?')}`
  a.download = ''
  document.body.appendChild(a)
  a.click()
  a.remove()
}
const analysisCollapsed = ref(
  getStorage('check-manage:ai-chat:analysis-collapsed', true))
watch(analysisCollapsed, v => setStorage('check-manage:ai-chat:analysis-collapsed', v))
// execution-audit：轨迹分析会话 → 原会话关联（从分析 Prompt 中提取目标 id）
const analysisTargetSid = computed(() => {
  if (!activeId.value) return null
  const firstUser = store.activeMessages.find((m) => m.role === 'user')
  const text = firstUser?.content?.find((p) => p.type === 'text')?.text ?? ''
  const m = text.match(/分析会话\s*(sess_[0-9a-f]+)/)
  return m ? m[1] : null
})
const streaming = computed(() => store.isStreaming)
// 分叉血缘（fork design §2.1）：侧栏列表已带 parentSessionId/parentTitle。
const forkLineage = computed(() => {
  if (!activeId.value) return null
  const meta = store.sessions.find((s) => s.id === activeId.value)
  if (!meta?.parentSessionId) return null
  return { parentSessionId: meta.parentSessionId, parentTitle: meta.parentTitle }
})
// 分叉作业进度（复制工作区可能数秒~分钟，composer 上方给阶段提示）。
const forkJob = computed(() => {
  const sid = activeId.value
  return sid ? store.forkJobs[sid] ?? null : null
})
const forkPhaseText = computed(() => {
  const phase = forkJob.value?.phase
  if (phase === 'copying') return '正在复制工作区…'
  if (phase === 'forking') return '正在创建 OpenCode 分叉会话…'
  if (phase === 'finalizing') return '正在复制对话记录…'
  return '正在准备分叉…'
})
async function openForkParent(parentSid: string) {
  try {
    await store.openSession(parentSid)
  } catch {
    ElMessage.error('打开源会话失败（可能已被删除）')
  }
}
/** 从某条消息分叉：assistant 保留到该回答结束；user 只保留该提问之前。 */
async function forkFromMessage(m: { id: string; role: string }) {
  const sid = activeId.value
  if (!sid || streaming.value) return
  if (store.forkJobs[sid]) {
    ElMessage.info('该会话已有分叉任务进行中')
    return
  }
  const scope = m.role === 'assistant'
    ? '保留到此条回答结束（含）'
    : '保留到此条提问之前（不含这条提问）'
  const isFirstUser = m.role === 'user'
    && store.activeMessages[0]?.id === m.id
  if (isFirstUser) {
    ElMessage.info('该消息之前没有对话，无需分叉')
    return
  }
  try {
    await ElMessageBox.confirm(
      `将在新会话中${scope}，并复制一份当前工作区文件（源会话不受影响）。`,
      '从这里分叉',
      { type: 'info', confirmButtonText: '创建分叉', cancelButtonText: '取消' },
    )
  } catch { return }
  try {
    const res = await store.forkSession(sid, m.id)
    ElMessage.success(res.mode === 'replay'
      ? '已创建分叉会话（上下文为近似重放，不含工具细节）'
      : '已创建分叉会话')
  } catch (e: any) {
    // 拦截器已 toast 服务端 message；这里只兜底非 HTTP 错误
    if (!e?.response && e?.message) ElMessage.error(e.message)
  }
}
// P0 §8.2：发送失败错误卡（保留原始输入，一键重试）。
const turnFailure = computed(() => store.activeTurnFailure)
const attachments = computed(() => store.activeAttachments)
const outputs = computed(() => store.activeOutputs)
// 用户上传到 uploads/ 的文件（上传后实时刷新可见）。
const uploads = computed(() => store.activeUploads)
// 产出文件抽屉内的目录分组：上传文件作为第一个分组，与 agent 产出（根目录、
// outputs/ 等）共用同一个抽屉卡片。
const fileDrawerGroups = computed<FileGroup<(typeof uploads.value)[number]>[]>(() => {
  const groups: FileGroup<(typeof uploads.value)[number]>[] = []
  if (uploads.value.length) {
    groups.push({ dir: 'uploads', label: '上传文件', files: uploads.value.slice() })
  }
  for (const g of groupedOutputs.value) groups.push(g)
  return groups
})
const fileDrawerTotal = computed(() => outputs.value.length + uploads.value.length)
// 执行计划（对齐 OpenCode TUI 的 todo 侧栏）：取会话里**最近一次** todowrite
// 的清单快照。agent 每次调 todowrite 都带全量列表，SSE 的 message.part.updated
// 会把新 tool part 实时 upsert 进消息流，这个 computed 随之自动重算——无需任何
// 轮询，面板即随 agent 推进步骤实时刷新。倒序扫描取第一个含清单的 todo part。
const activeTodos = computed(() => {
  const msgs = messages.value
  for (let i = msgs.length - 1; i >= 0; i--) {
    const m = msgs[i]
    if (!m || m.role !== 'assistant' || !Array.isArray(m.content)) continue
    for (let j = m.content.length - 1; j >= 0; j--) {
      const p = m.content[j]
      if (!p || p.type !== 'tool_use') continue
      const todos = parseTodos(p)
      if (todos) return todos
    }
  }
  return []
})

// 执行轨迹:全量扫描消息流里的 todowrite 快照并做状态 diff,给每个步骤锚定
// 「开始执行/完成」的消息位置与耗时——todo 面板由此可跳转到上下文。锚点完全
// 由已持久化的消息流重算,刷新页面/换会话回来仍然有效。
const todoTrace = computed<TodoTraceItem[]>(() => buildTodoTrace(messages.value))
// 当前被「定位」高亮的消息下标(短暂脉冲后自动清除)。
const locatedMsgIdx = ref<number | null>(null)
let locatedTimer: ReturnType<typeof setTimeout> | null = null

// 子代理的执行计划(轮询自子会话消息,每个有 todo 的委托一个分组)
const subtaskTodoGroups = computed<SubtaskTodoGroup[]>(() => {
  const g = store.subtaskTodoGroups[activeId.value ?? ''] ?? {}
  return Object.values(g).filter(grp => grp.todos && grp.todos.length)
})

function locateSubtaskDelegate(grp: SubtaskTodoGroup) {
  locateTodoStep(grp.delegateMsgIdx)
}

function locateTodoStep(msgIdx: number) {
  locatedMsgIdx.value = null
  // 可视区窗口兜底：目标还在未渲染区 → 先扩窗覆盖，再等 DOM 落定滚动
  ensureMsgVisible(msgIdx)
  void nextTick(() => {
    const el = document.querySelector(`[data-msg-idx="${msgIdx}"]`)
    el?.scrollIntoView({ behavior: 'smooth', block: 'center' })
    locatedMsgIdx.value = msgIdx
    if (locatedTimer) clearTimeout(locatedTimer)
    locatedTimer = setTimeout(() => { locatedMsgIdx.value = null }, 2400)
  })
}

// ---- 会话大纲（右侧面板，spec 2026-10-25-session-outline §6）：
// 用户输入导航 + 跨分页精准定位 + 滚动跟随 ----
const outlineCollapsed = ref<boolean>(getStorage(STORAGE_KEYS.AI_CHAT_OUTLINE_COLLAPSED, false))
function toggleOutline() {
  outlineCollapsed.value = !outlineCollapsed.value
  setStorage(STORAGE_KEYS.AI_CHAT_OUTLINE_COLLAPSED, outlineCollapsed.value)
}
// 大纲 = 后端 turns + 内存里仍为 local_* 的在途用户消息（发送成功后气泡 id
// 被就地改写成服务端 id，改写后自然只从 turns 来，不存在重复）
const outlineTurns = computed<SessionTurn[]>(() => {
  const id = activeId.value
  if (!id) return []
  const serverTurns = store.turnsBySession[id] ?? []
  const local = (store.messages[id] ?? [])
    .filter(m => m.role === 'user' && m.id.startsWith('local_'))
    .map(m => ({ id: m.id, seq: m.seq, createdAt: m.createdAt, preview: previewOfParts(m.content), local: true }))
  return [...serverTurns, ...local]
})
const activeTurnSeq = ref<number | null>(null)
// 点击脉冲：id 版（todo 面板 locatedMsgIdx 是下标版，两者并存；历史前插不打歪 id 锚点）
const locatedMsgId = ref<string | null>(null)
let locatedIdTimer: ReturnType<typeof setTimeout> | null = null
function locateMessageById(mid: string) {
  locatedMsgId.value = null
  // 可视区窗口兜底：目标在未渲染区 → 先扩窗覆盖（大纲跳转/搜索定位）
  const idx = (messages.value ?? []).findIndex((m) => m.id === mid)
  if (idx >= 0) ensureMsgVisible(idx)
  void nextTick(() => {
    document.querySelector(`[data-msg-id="${CSS.escape(mid)}"]`)
      ?.scrollIntoView({ behavior: 'smooth', block: 'center' })
    locatedMsgId.value = mid
    if (locatedIdTimer) clearTimeout(locatedIdTimer)
    locatedIdTimer = setTimeout(() => { locatedMsgId.value = null }, 2400)
  })
}
async function jumpToMessage(sid: string, messageId: string, seq: number | null) {
  if (seq == null || !(await store.ensureLoadedUntil(sid, seq))) {
    void store.loadTurns(sid)
    ElMessage.warning('该消息可能已被删除')
    return
  }
  locateMessageById(messageId)
}
async function locateTurn(t: SessionTurn) {
  const id = activeId.value
  if (!id) return
  if (t.seq == null) { locateMessageById(t.id); return }  // 本地在途消息必在窗口内
  await jumpToMessage(id, t.id, t.seq)
}
// scroll-spy：视口顶部覆盖到哪条消息 → 大纲跟随高亮其所属回合
function updateActiveTurn() {
  const el = getScrollEl()
  const id = activeId.value
  if (!el || !id) return
  const msgs = store.messages[id] ?? []
  // 贴底特例（TOC scroll-spy 尾节问题）：滚到底时视口顶仍在倒数第二轮内，
  // 但用户在读最后一轮 → 高亮最后一轮（TC-OUTLINE-03）。
  if (distanceFromBottom(el) <= SCROLL_BOTTOM_THRESHOLD) {
    activeTurnSeq.value = lastUserTurnSeq(msgs)
    return
  }
  const top = el.getBoundingClientRect().top + 8
  let mi = 0
  el.querySelectorAll<HTMLElement>('[data-msg-idx]').forEach((n) => {
    const idx = Number(n.dataset.msgIdx)
    if (!Number.isNaN(idx) && n.getBoundingClientRect().top <= top) mi = Math.max(mi, idx)
  })
  activeTurnSeq.value = nearestUserTurnSeq(msgs, mi)
}
let outlineSpyTimer: ReturnType<typeof setTimeout> | null = null
function onChatScrollAll() {
  onChatScroll()  // 既有贴底/未读逻辑（useChatScroll）
  if (outlineSpyTimer) return
  outlineSpyTimer = setTimeout(() => { outlineSpyTimer = null; updateActiveTurn() }, 200)
}
watch(() => messages.value.length, () => { void nextTick(updateActiveTurn) })
// 产出文件按目录分组，每个目录一个可折叠分组（默认展开）。
const groupedOutputs = computed(() => groupFilesByDir(outputs.value))
// 文件抽屉整体一键折叠（隐藏/恢复全部目录分组，不改变各分组自身的折叠状态）。
const fileDrawerCollapsed = ref(false)
const outputsCollapsed = reactive<Record<string, boolean>>({})
function toggleOutputGroup(dir: string) { outputsCollapsed[dir] = !outputsCollapsed[dir] }
const changes = computed<ChangedFile[]>(() => store.activeChanges)

// 变更面板只展示新增/修改，不列出删除（后端已过滤 deleted）
const groupedChanges = computed(() => ({
  added: changes.value.filter((c) => c.status === 'added'),
  modified: changes.value.filter((c) => c.status === 'modified'),
}))

const collapsed = reactive<Record<'added' | 'modified', boolean>>({
  added: false,
  modified: false,
})
function toggleGroup(k: 'added' | 'modified') { collapsed[k] = !collapsed[k] }

const GROUP_META: { key: 'added' | 'modified'; label: string; type: any }[] = [
  { key: 'added', label: '新增', type: 'success' },
  { key: 'modified', label: '修改', type: 'warning' },
]

// 富渲染预览统一走 FilePreviewDialog（与数据页文件字段同一套，懒加载重型库）：
//   docx/excel/pptx/pdf → @vue-office 渲染；图片 → <img>；Markdown → 排版渲染。
// 这些格式当纯文本/diff 展示无意义（这就是 xlsx/png/md 预览"打不开/只显示源码"
// 的根因）。其余文本/代码仍走原有的 diff/文本预览抽屉（带行号，更适合代码）。
const RICH_PREVIEW_KINDS = ['docx', 'excel', 'pptx', 'pdf', 'image', 'markdown'] as const
const officePreviewVisible = ref(false)
const officePreviewFile = ref<{ name: string; url: string } | null>(null)
function openRichPreview(name: string, path: string): boolean {
  const kind = previewKind(name)
  if (!RICH_PREVIEW_KINDS.includes(kind as (typeof RICH_PREVIEW_KINDS)[number])) return false
  if (!activeId.value) return false
  officePreviewFile.value = { name, url: fileUrl(path) }
  officePreviewVisible.value = true
  return true
}

async function previewChange(c: ChangedFile) {
  if (c.status === 'deleted' || !activeId.value) return
  // 图片/Office 无法做文本 diff，直接富渲染；Markdown 不走 FilePreviewDialog，
  // 打开 diff 抽屉默认「渲染预览」模式，抽屉头可切「diff 对照」看改动。
  const name = c.path.split('/').pop() || c.path
  if (previewKind(name) !== 'markdown' && openRichPreview(name, c.path)) return
  diffFile.value = c.path
  diffData.value = null
  diffRenderContent.value = ''
  diffRenderMode.value = 'rendered'
  diffOpen.value = true
  diffLoading.value = true
  const isMd = previewKind(c.path.split(/[\\/]/).pop() || '') === 'markdown'
  try {
    const [res, preview] = await Promise.all([
      getFileDiff(activeId.value, c.path),
      isMd
        ? getFilePreview(activeId.value, c.path).catch(() => null)
        : Promise.resolve(null),
    ])
    diffData.value = res
    // status null = this path is no longer a current change (the panel list
    // drifted out of sync with the workspace — e.g. the file was reverted or
    // removed since the last scan). Re-scan so the stale row disappears; the
    // drawer shows a clear "no diff" message instead of dead-ending.
    if (res.status === null) store.loadChanges(activeId.value)
    diffRenderContent.value = preview && !preview.binary ? preview.content : ''
  } catch {
    ElMessage.error('预览失败')
    diffOpen.value = false
  } finally {
    diffLoading.value = false
  }
}
// 文件抽屉预览：Office/图片/Markdown 走 FilePreviewDialog 富渲染；
// 其余文本/代码复用 diff 抽屉（走 git-independent 的 /preview 读文件内容）。
async function previewOutput(f: { name: string; path: string }) {
  if (!activeId.value) return
  if (openRichPreview(f.name, f.path)) return
  diffFile.value = f.path
  diffData.value = null
  diffOpen.value = true
  diffLoading.value = true
  try {
    const r = await getFilePreview(activeId.value, f.path)
    diffData.value = r.binary
      ? { status: 'added', content: '（二进制文件，无法预览，请下载查看）', truncated: false }
      : { status: 'added', content: r.content, truncated: r.truncated }
  } catch {
    ElMessage.error('预览失败')
    diffOpen.value = false
  } finally {
    diffLoading.value = false
  }
}
const reasoning = computed(() => (activeId.value ? store.reasoning[activeId.value] || '' : ''))
// 思考中（live）块限高内滚后，推理文本在块内增长：流式期间把内滚区钉在
// 底部，用户始终看到最新推理（等价于此前整页跟随的行为）。回合结束
// autoCollapse 收起，无需再滚。
const liveThinkingRef = ref<{ rootEl?: HTMLElement } | null>(null)
watch(reasoning, async () => {
  if (!thinking.value) return
  await nextTick()
  const pre = liveThinkingRef.value?.rootEl?.querySelector<HTMLElement>(
    '.elx-thinking__content pre')
  if (pre) pre.scrollTop = pre.scrollHeight
})
const fileUrl = (path: string) => downloadFileUrl(activeId.value || '', path)
const thinking = computed(() => (activeId.value ? !!store.thinking[activeId.value] : false))
const pendingQuestion = computed(() => store.activePendingQuestion)
const pendingPermission = computed(() => store.activePendingPermission)
const pendingPermissionExtra = computed(() => store.activePendingPermissionExtra)

// P0 执行所有权（ai-harness-p0 spec §7.1 前端配合）：非终态批子会话由后台
// 执行器独家驱动——composer 禁用并提示；终态批子会话可发送（经 continue 通道）。
const fitBadge = computed(() => {
  const id = activeId.value
  if (!id) return null
  const fits = store.fitSummary[id]
  if (!fits || !fits.length) return null
  const avg = Math.round(fits.reduce((s, f) => s + (f.score || 0), 0) / fits.length)
  const worst = fits.reduce((w, f) => {
    const order: Record<string, number> = { diverged: 0, partial: 1, fit: 2 }
    return (order[f.status] ?? 3) < (order[w.status] ?? 3) ? f : w
  }, fits[0])
  const textMap: Record<string, string> = { fit: '拟合', partial: '部分拟合', diverged: '偏离', no_trace: '无轨迹', parse_error: '解析失败', no_steps: '未定义步骤' }
  return { score: avg, text: textMap[worst.status] || worst.status }
})
function gotoSkillOpt() {
  router.push({ path: '/admin/ai-batches', query: { tab: 'skillopt' } })
}
const activeBatchInfo = computed(() => {
  const id = activeId.value
  if (!id) return null
  const child = batches.activeSessions.find((s) => s.id === id)
  if (!child) return null
  const b = batches.activeBatch
  // 模型显示当前子任务自己的（多模型轮询分配快照）；无快照（单模型批/
  // 旧批）回退批级——批级 model 恒为首模型,照搬会让每个子任务都显示同一个
  return { status: child.status, agent: b?.agent || '',
           model: child.model || b?.model || '',
           batchId: b?.id || '', childId: child.id }
})
// 无人值守的批子会话不允许 ask：清掉 selectSession 时可能加载到的挂起
// 询问/授权（OC 侧由批任务清扫自动拒绝，见 batch_engine._reject_pending_*）
watch(activeBatchInfo, (info) => {
  if (info && activeId.value) {
    store.clearPendingRequests(activeId.value)
    store.pendingQuestion[activeId.value] = null
  }
})
// 后端权威；前端只是 UX——非终态批子会话禁发。
const batchControlled = computed(() =>
  !!activeBatchInfo.value && ['pending', 'running', 'paused'].includes(activeBatchInfo.value.status))
// 终态批子会话：发送改走批任务 continue 端点（worker 串行消费）。
const batchTerminal = computed(() =>
  !!activeBatchInfo.value && ['completed', 'failed', 'cancelled', 'partial'].includes(activeBatchInfo.value.status))

// 运行中也允许发送（进插话队列，回合结束后自动发出），只要求有内容或附件。
const canSend = computed(() =>
  !batchControlled.value && !!(input.value.trim() || attachments.value.length))

// ---- bypass 模式（spec 2026-10-31 §2.4 前端落点）----
const isGuest = computed(() => authStore.isGuest)
const permissionMode = computed(() =>
  store.sessions.find((s) => s.id === activeId.value)?.permissionMode ?? 'ask')
const autoApprovedChips = computed(() =>
  activeId.value ? store.autoApproved[activeId.value] ?? [] : [])

async function onToggleBypass() {
  const sid = activeId.value
  if (!sid) return
  const next = permissionMode.value === 'bypass' ? 'ask' : 'bypass'
  try {
    await store.setPermissionMode(sid, next)
    ElMessage.success(next === 'bypass' ? 'Bypass 已开启：权限询问将自动放行' : '已切回确认模式')
  } catch {
    ElMessage.error('权限模式切换失败')
  }
}

// ---- Artifacts (Claude-style file preview + version history) ----
// Group artifacts by filename across the whole session. Named files (the fence
// info string is a filename) accumulate versions; generic blocks stay singletons.
const versionMap = computed(() => {
  const map = new Map<string, ArtifactVersion[]>()
  for (const m of messages.value) {
    if (m.role !== 'assistant') continue
    for (const p of m.content) {
      if (p.type !== 'text' || !p.text) continue
      let ci = 0
      for (const seg of splitArtifacts(p.text)) {
        if (seg.type !== 'code') continue
        const lang = sniffLang(seg.lang, seg.code)
        const fn = artifactFilename(lang, ci)
        ci++
        const arr = map.get(fn) ?? []
        arr.push({ lang, code: seg.code })
        map.set(fn, arr)
      }
    }
  }
  return map
})
function fileNameOf(seg: CodeSegment, idx: number): string {
  return artifactFilename(sniffLang(seg.lang, seg.code), idx)
}
function versionsForSeg(seg: CodeSegment, idx: number): ArtifactVersion[] {
  const fn = fileNameOf(seg, idx)
  return versionMap.value.get(fn) ?? [{ lang: sniffLang(seg.lang, seg.code), code: seg.code }]
}

const previewOpen = ref(false)
const preview = ref<{ filename: string; versions: ArtifactVersion[] } | null>(null)
const diffOpen = ref(false)
const diffData = ref<FileDiff | null>(null)
const diffFile = ref('')
const diffLoading = ref(false)
// Markdown 变更文件的双模式：渲染预览（排版读内容）/ diff 对照（看改动）。
const diffRenderMode = ref<'rendered' | 'diff'>('rendered')
const diffRenderContent = ref('')
const diffIsMd = computed(() =>
  previewKind((diffFile.value || '').split(/[\\/]/).pop() || '') === 'markdown')
function openPreview(seg: CodeSegment, idx: number) {
  preview.value = { filename: fileNameOf(seg, idx), versions: versionsForSeg(seg, idx) }
  previewOpen.value = true
}

// User-triggered script run: execute the artifact's code server-side to produce
// the result file, then refresh 产出文件. Keyed by the artifact's code so the
// card shows a per-card running spinner.
const runningCode = ref<string | null>(null)
async function runArtifact(seg: CodeSegment, idx: number) {
  if (!activeId.value || runningCode.value) return
  const sid = activeId.value
  const filename = fileNameOf(seg, idx)
  runningCode.value = seg.code
  try {
    const res = await runScript(sid, seg.code, filename)
    await store.loadFiles(sid)
    // append the run result as a (persisted) message so it stays in history
    store.appendMessage(sid, {
      id: res.messageId || 'run_' + Date.now(),
      role: 'assistant',
      content: [{
        type: 'run_result', filename,
        exitCode: res.exitCode, timedOut: res.timedOut,
        stdout: res.stdout, stderr: res.stderr, outputFiles: res.outputFiles,
      }],
    })
    if (res.exitCode === 0) {
      const n = res.outputFiles.length
      ElMessage.success(n ? `运行完成，生成 ${n} 个文件` : '运行完成')
    } else {
      ElMessage.error('脚本运行出错，详见运行结果')
    }
    void pinToBottom()
  } catch {
    ElMessage.error('运行失败')
  } finally {
    runningCode.value = null
  }
}

// isRunResultOnly / parseQueryResult 已随消息气泡模板迁入 MessageBubble.vue

// 滚动门控（F4）：只有贴底时才跟随流式自动滚动；用户上滑回看时不被打断，
// 期间新消息计入 unread，由「回到底部」浮动按钮承载。
// - 消息条数变化 = 新消息：贴底跟随，否则累计未读
watch(() => messages.value.length, () => onChatNewMessage())
// - 同一消息内的文本/思考增量：贴底才跟随，不累计未读。
//   廉价键只盯尾部消息（流式目标恒为尾行，part 到达即 parts.length 变化；
//   文本 delta 反映在尾 part 文本长度上）。此前的 watch key 把全部消息全文
//   join 成一个巨型字符串——任何响应式变更都要 O(全量文本) 拼串比较，
//   200 条大消息会话单次就是几十 MB 字符串。
//   旧 key 唯一多覆盖的场景是「窗口中段旧消息的 text part 原地改写」——
//   整替类变更（reload/merge）消息条数必变，已由上面的长度 watch 兜住。
const streamDeltaKey = computed(() => {
  const msgs = messages.value
  const last = msgs[msgs.length - 1]
  if (!last) return '0'
  let chars = 0
  for (const p of last.content) chars += ((p as { text?: string }).text ?? '').length
  return `${msgs.length}|${last.id}|${last.content.length}|${chars}`
})
watch(streamDeltaKey, () => onChatStreamDelta())
watch(reasoning, () => onChatStreamDelta())
// 切换会话：恢复贴底并滚到最新（消息异步加载后由长度 watch 再次跟随）
watch(activeId, (newId, oldId) => {
  void pinToBottom()
  // 草稿按会话隔离：离开旧会话前同步落盘，进入新会话恢复它自己的草稿。
  // welcome 屏（无会话）里已输入的文字带到刚创建的会话，不静默丢失。
  const carry = oldId ? '' : input.value
  if (oldId) writeDraft(oldId, input.value)
  if (_draftTimer) { clearTimeout(_draftTimer); _draftTimer = null }
  input.value = carry || (newId ? readDraft(newId) : '')
  cursorPos.value = input.value.length
  _inputSessionId = newId || null
})
// 输入防抖落盘（watch 必须在 activeId 定义之后：回调读取会话归属）。
watch(input, (v) => {
  const sid = _inputSessionId
  if (!sid) return
  if (_draftTimer) clearTimeout(_draftTimer)
  _draftTimer = setTimeout(() => {
    _draftTimer = null
    writeDraft(sid, v)
  }, 300)
})

// Live view for a running batch child: SSE drives token-level live rendering
// (the backend emits a mid-turn snapshot burst at subscribe time so attaching
// mid-run still renders in-flight subagent blocks — see store
// _adoptStreamTarget). This poll is only the fallback for when the stream is
// absent/reconnecting; while live, store.reloadMessages is a guarded no-op.
// The watch keys on activeId AND the batch children's statuses, so it (re)starts
// when the child's status becomes known/running and stops on completion (with a
// final refresh). Keying only on activeId would miss the case where
// activeSessions loads after the child is opened.
let liveTimer: ReturnType<typeof setInterval> | null = null
function stopLivePoll() { if (liveTimer) { clearInterval(liveTimer); liveTimer = null } }
watch(
  [activeId, () => batches.activeSessions.map((s) => `${s.id}:${s.status}`).join('|'),
   () => store.streamSid, () => store.streamStatus[activeId.value ?? '']],
  () => {
    stopLivePoll()
    const id = activeId.value
    if (!id) return
    const child = batches.activeSessions.find((s) => s.id === id)
    if (!child) return                       // not a child of the selected batch
    store.reloadMessages(id)                  // reflect latest (covers completion)
    // SSE 已订阅该子会话:token 级实时渲染由事件流负责,不轮询;
    // 重连期间(streamStatus==='reconnecting')保留轮询兜底,避免完全停滞。
    if (store.streamSid === id && store.streamStatus[id] !== 'reconnecting') return
    if (child.status === 'running') {
      liveTimer = setInterval(() => store.reloadMessages(id), 2500)
    }
  },
  { immediate: true },
)
onUnmounted(stopLivePoll)

function shortId(id: string) { return (id || '').slice(0, 8) }
async function copyId(id: string, kind: string) {
  try {
    await navigator.clipboard.writeText(id)
    ElMessage.success(`${kind} ID 已复制：${id}`)
  } catch {
    ElMessage({ message: `${kind} ID：${id}`, type: 'info', duration: 10000, showClose: true })
  }
}
function batchStatusLabel(s: string) {
  return ({ pending: '待运行', running: '正在运行', completed: '已完成',
            failed: '失败', paused: '已暂停', cancelled: '已取消',
            partial: '部分完成' } as Record<string, string>)[s] || s
}

// 侧边栏「执行中」状态图标的服务端数据源：轻量批量端点轮询。本标签页
// streaming 即时生效，这里补的是跨标签页/刷新后仍在跑的回合（服务端真相）。
let runningPollTimer: ReturnType<typeof setInterval> | null = null
function stopRunningPoll() {
  if (runningPollTimer) { clearInterval(runningPollTimer); runningPollTimer = null }
}
function startRunningPoll() {
  if (runningPollTimer) return
  store.refreshRunningSessions()
  runningPollTimer = setInterval(() => { store.refreshRunningSessions() }, 5000)
}

// ContentArea 用 <keep-alive> 缓存路由页：离开 AI 助手页走 deactivated 而非
// unmounted。旧实现只在 onUnmounted 停轮询、且从不关聊天 SSE——离开页面后
// 每条 SSE 仍整段占着一个 waitress 线程（批事件流再占一条），生产累积超过
// 线程池 64 就会让所有 REST 请求排队到前端 30s 超时。这里在失活/后台时
// 停轮询并关闭 SSE，回到页面/可见时重连（重连路径带快照爆发 + runtime-state
// 对账）；浏览器 tab 隐藏但回合仍在流式时保留 SSE，等回合结束再停。
let routeActive = true
let hasDeactivated = false
function isPageInteractive() { return routeActive && !document.hidden }
function pauseChatRealtime() {
  stopRunningPoll()
  store.suspendStream()
}
function resumeChatRealtime() {
  if (!isPageInteractive()) return
  store.resumeStream()
  startRunningPoll()
}
function onVisibilityChange() {
  if (document.hidden) {
    stopRunningPoll()
    if (!streaming.value) store.suspendStream()
  } else if (routeActive) {
    resumeChatRealtime()
  }
}
watch(streaming, (is) => {
  if (!is && !isPageInteractive()) store.suspendStream()
})

onMounted(async () => {
  document.addEventListener('visibilitychange', onVisibilityChange)
  await restoreFromQuery()
  if (!routeActive) return  // 挂载期间已切走：onDeactivated 已停流清理，勿重新拉起
  // pre-fetch models and agents for the dropdowns (best-effort)
  fetchModels()
  fetchAgents()
  // load batch list for the unified sidebar
  batches.fetchList().then(() => batches.startListPolling()).catch(() => {})
  if (isPageInteractive()) {
    resumeChatRealtime()
  } else if (!streaming.value) {
    // 后台 tab 打开 AI 页：restoreFromQuery 可能已建流，立即暂停释放线程
    store.suspendStream()
  }
})
onActivated(() => {
  routeActive = true
  batches.setRouteActive(true)
  if (!hasDeactivated) return  // 初次挂载：onMounted 已完成启动
  if (isPageInteractive()) resumeChatRealtime()
})
onDeactivated(() => {
  hasDeactivated = true
  routeActive = false
  batches.setRouteActive(false)
  pauseChatRealtime()
})
onUnmounted(() => {
  document.removeEventListener('visibilitychange', onVisibilityChange)
  routeActive = false
  batches.setRouteActive(false)
  // 离开页面前把当前输入落盘（防抖计时器可能还没触发）。
  if (_inputSessionId) writeDraft(_inputSessionId, input.value)
  if (_draftTimer) clearTimeout(_draftTimer)
  batches.stopListPolling()
  store.suspendStream()
  stopRunningPoll()
  if (_sessionSearchTimer) clearTimeout(_sessionSearchTimer)
})

async function newSession() {
  try { await store.startNewSession() } catch { ElMessage.error('创建会话失败') }
}
async function selectSession(id: string) {
  if (id !== activeId.value) await store.openSession(id)
  store.hydrateSessionModel(id)
  store.hydrateSessionVariant(id)
  store.hydrateSessionAgent(id)
}
// Batch children are worker-driven, but since OpenCode ≥1.15 streams token
// deltas we open them WITH the SSE stream: token-level live rendering, same as
// interactive sessions. The worker remains the sole persistence writer — the
// SSE proxy never persists batch children, and session.idle converges the view
// via _reloadPersisted. The 2.5s reload poll below is kept only as a fallback
// for when the SSE stream is not subscribed (or is reconnecting).
async function selectBatchChild(id: string) {
  if (id !== activeId.value) await store.openSession(id)
}

// /ai-chat?session=<id> 直开恢复（批任务通知铃铛的点击落在这里）。抽成函数：
// 组件已在 /ai-chat 页时点铃铛只变 query 不重挂载，必须靠 watch 兜住。
async function restoreFromQuery() {
  try {
    await store.loadSessions()
    const querySessionId = route.query.session as string | undefined
    if (querySessionId && sessions.value.some((s: any) => s.id === querySessionId)) {
      await store.openSession(querySessionId)
      store.hydrateSessionModel(querySessionId)
      store.hydrateSessionVariant(querySessionId)
      store.hydrateSessionAgent(querySessionId)
      return
    }
    if (!querySessionId) return
    // 不在会话列表里 → 可能是批任务子会话(列表接口不含它们;批任务完成
    // 通知的点击就落在这里),也可能是轨迹分析会话(kind=trace_analysis,
    // 同样不进列表)。批子会话找到所属批次、选中之;否则按 id 直开会话。
    try {
      const { batchId } = await getBatchOfSession(querySessionId)
      await batches.fetchList()
      await batches.selectBatch(batchId)
      await selectBatchChild(querySessionId)
    } catch {
      try {
        await store.openSession(querySessionId)
        store.hydrateSessionModel(querySessionId)
        store.hydrateSessionVariant(querySessionId)
        store.hydrateSessionAgent(querySessionId)
      } catch {
        if (sessions.value.length) {
          await store.openSession(sessions.value[0].id)
          store.hydrateSessionModel(sessions.value[0].id)
          store.hydrateSessionVariant(sessions.value[0].id)
          store.hydrateSessionAgent(sessions.value[0].id)
        }
      }
    }
  } catch { /* surfaced by interceptor */ }
}
// 页内点击铃铛：query 变化即恢复（_t 时间戳由 NotificationBell 附带，保证
// 重复点击同一通知也能再次触发）。
watch(() => route.query, (q) => {
  if (q.session) void restoreFromQuery()
})
async function renameSession(id: string, current: string) {
  try {
    const res = await ElMessageBox.prompt('重命名会话', '重命名', { inputValue: current })
    const value = (res as { value?: string }).value
    if (value?.trim()) await store.renameSession(id, value.trim())
  } catch { /* cancelled */ }
}
async function closeSessionItem(id: string) {
  try {
    await ElMessageBox.confirm('关闭该会话？关闭后可重新打开，历史会保留。', '关闭会话', {
      confirmButtonText: '关闭', cancelButtonText: '取消',
    })
    await store.closeSession(id)
  } catch { /* cancelled */ }
}
async function reopenSessionItem(id: string) {
  try {
    await store.reopenSession(id)
    await selectSession(id)
  } catch { ElMessage.error('重开会话失败') }
}
async function deleteSessionItem(id: string) {
  try {
    await ElMessageBox.confirm('删除该会话？删除后不可恢复，会话与历史将不再可见。', '删除会话', {
      type: 'warning', confirmButtonText: '删除', cancelButtonText: '取消',
    })
    await store.deleteSession(id)
    writeDraft(id, '')  // 会话已删除，草稿一并清理
    ElMessage.success('已删除')
  } catch (e: unknown) {
    if (e !== 'cancel' && e !== 'close') ElMessage.error('删除会话失败')
  }
}
async function clearSessionItem(id: string) {
  try {
    await ElMessageBox.confirm('清空该会话？将清空对话历史和工作区内的全部文件，不可恢复；会话本身保留，可继续使用。', '清空会话', {
      type: 'warning', confirmButtonText: '清空', cancelButtonText: '取消',
    })
    await store.clearSession(id)
    writeDraft(id, '')  // 上下文整体重置，草稿不再有意义
    if (activeId.value === id) input.value = ''
    ElMessage.success('已清空')
  } catch (e: unknown) {
    if (e !== 'cancel' && e !== 'close') ElMessage.error('清空会话失败')
  }
}

function pickFiles() { fileInputEl.value?.click() }
async function onFilesPicked(e: Event) {
  const files = (e.target as HTMLInputElement).files
  if (!files) return
  await uploadPickedFiles(Array.from(files))
  ;(e.target as HTMLInputElement).value = ''
}

// 附件三入口（粘贴/拖拽/选择器）共用同一上传通路：任意文件都上传为附件。
// png/jpg/jpeg/webp/gif 由后端识别为图片内联给模型；其余文件按文本内容或
// 工作区路径交给 agent。bmp/HEIC 等图片后端不内联，仍作为普通文件上传，
// 但明确提示模型看不到图，避免用户误以为已识别。
const IMAGE_EXT_RE = /\.(png|jpe?g|webp|gif)$/i
const UNSUPPORTED_IMAGE_EXT_RE = /\.(bmp|heic|heif|tiff?|avif|ico)$/i

function isImagePath(p: string) { return IMAGE_EXT_RE.test(p) }

async function uploadPickedFiles(files: (File | null)[]) {
  const usable = files.filter((f): f is File => !!f)
  if (!usable.length) return
  // composer 在 welcome 屏也渲染：粘贴/拖拽可能先于任何会话发生，与选择器
  // 路径对齐——先兜底建会话，否则 uploadAttachment 抛 'no active session'。
  if (!activeId.value) await newSession()
  for (const f of usable) {
    try {
      await store.uploadAttachment(f)   // 内部自取 activeSessionId，落 attachments + loadFiles
    } catch { ElMessage.error(`上传失败：${f.name}`) }
  }
  if (usable.some((f) => UNSUPPORTED_IMAGE_EXT_RE.test(f.name))) {
    ElMessage.warning('这些图片格式不支持内联识别，已作为普通文件上传')
  }
}

function onPaste(e: ClipboardEvent) {
  const files = Array.from(e.clipboardData?.items || [])
    .filter(i => i.kind === 'file').map(i => i.getAsFile())
  // 有文件项就拦（任意文件都走上传；纯文本粘贴无文件项，不受影响）。
  if (!files.some(f => !!f)) return
  e.preventDefault()
  void uploadPickedFiles(files)
}

function onDrop(e: DragEvent) {
  // 文本拖放（types 无 'Files'）直接放行走浏览器默认插入——本 handler 挂在
  // composer card 上，会截获 textarea 冒泡上来的 drop，无条件 preventDefault
  // 会把「拖选中文本进输入框」的默认插入一并取消（评审确认回归）。
  if (!e.dataTransfer?.types?.includes('Files')) return
  // 文件拖放无条件先拦：否则浏览器把拖入的文件当导航，整个页面被文件覆盖
  // （终审 Minor #4）。任意文件都走同一上传通路（图片内联，其余按文件）。
  e.preventDefault()
  const files = Array.from(e.dataTransfer?.files || [])
  if (files.length === 0) return
  void uploadPickedFiles(files)
}

const skillInput = ref<HTMLInputElement | null>(null)

function handleAddMenu(cmd: string) {
  if (cmd === 'file') pickFiles()
  else if (cmd === 'skill') skillInput.value?.click()
  else if (cmd === 'memory') showMemoryManager.value = true
}

// Backend emits a specific `code` for every validation failure; map them to
// friendly Chinese hints so the user can act on the error (instead of a
// generic "技能添加失败").
const SKILL_ERR_MSG: Record<string, string> = {
  SKILL_EXISTS: '该技能已存在；请改 zip 里的 name 后再传',
  SKILL_ZIP_INVALID: 'zip 文件已损坏',
  SKILL_ZIP_TOO_LARGE: 'zip 超过 5 MiB 上限',
  SKILL_ZIP_TOO_MANY_FILES: 'zip 文件数过多（>200）',
  SKILL_ZIP_UNSAFE: 'zip 含非法路径，已拒绝',
  INVALID_SKILL_ZIP: 'zip 里缺少 SKILL.md',
  INVALID_SKILL_NAME: '技能名只能包含字母/数字/下划线/短横线',
  BAD_FILE: '请选择一个 .zip 文件',
}

async function onSkillPicked(e: Event) {
  const input = e.target as HTMLInputElement
  const f = input.files?.[0]
  input.value = ''
  if (!f) return
  if (!activeId.value) await newSession()
  try {
    const res = await store.uploadSkill(f)
    ElMessage.success(`已添加技能：${res.name}`)
  } catch (err: any) {
    const code: string | undefined = err?.response?.data?.code
    ElMessage.error(
      (code && SKILL_ERR_MSG[code]) || err?.response?.data?.error || '技能添加失败',
    )
  }
}

function acceptItem(item: PaletteItem) {
  if (item.kind === 'agent' || item.kind === 'file') {
    const tok = activeAtToken(input.value, cursorPos.value)
    if (tok) {
      const before = input.value.slice(0, tok.start)
      const after = input.value.slice(tok.end)
      const insert = '@' + item.name + ' '
      input.value = before + insert + after
      cursorPos.value = before.length + insert.length
    }
    // 搜索命中的文件可能不在 loadFiles 全集里（仓库文件被 list 扫描跳过），
    // 并入 outputs 组让气泡 chip 与点击预览可解析。
    if (item.file && activeId.value) store.ensureMentionFile(activeId.value, item.file)
    return
  }
  if (item.kind === 'skill') input.value = '使用 `' + item.name + '` 技能:'
  else input.value = '/' + item.name + ' '
  activeIndex.value = 0
}

// 用户气泡里点击 @文件 chip → 打开文件预览（富预览优先，回退 diff 抽屉）。
function onMentionPreview(path: string) {
  previewOutput({ name: path.split('/').pop() || path, path })
}

// User-bubble Copy / Edit / Retry. Edit + Retry are destructive (delete the
// message and everything after it), so they go through ElMessageBox.confirm.
function messageText(m: AiMessage): string {
  return m.content
    .filter((p) => p.type === 'text' && (p as any).text)
    .map((p) => (p as any).text as string)
    .join('\n')
}

async function copyMessage(m: AiMessage) {
  const text = messageText(m)
  if (!text) return
  if (await copyText(text)) ElMessage.success('已复制')
  else ElMessage.error('复制失败')
}

/** P0 §8.2：复制失败错误卡的详情，便于反馈/存档。 */
async function copyFailureDetail() {
  const f = turnFailure.value
  if (!f) return
  const detail = `本轮执行失败\n错误原因：${f.message}\n原始输入：${f.content || '（无）'}`
  if (await copyText(detail)) ElMessage.success('已复制错误详情')
  else ElMessage.error('复制失败')
}

/** P2 §6.3：模板「插入」→ 写入输入框，保留用户编辑/确认，绝不直接发送。 */
function onApplyTemplate(t: AiChatPromptTemplate) {
  input.value = t.content
  showTemplateManager.value = false
  ElMessage.success('模板已插入输入框，可继续编辑后发送')
}

// ---- 撤销/重做（undo-redo spec §2.7） ----
const revertBanner = computed(() =>
  store.revertState[activeId.value ?? ''] ?? null)
const bannerDismissed = ref(false)
watch(activeId, () => { bannerDismissed.value = false })

// /undo 命令把被撤文本装回输入框（store 不持有 DOM，经 composerRefill 中转）
watch(() => store.composerRefill[activeId.value ?? ''], (t) => {
  if (t && activeId.value) {
    input.value = t
    store.composerRefill[activeId.value] = null
  }
})

async function onRedo() {
  if (!activeId.value || streaming.value) return
  try {
    await store.redoSession(activeId.value)
    ElMessage.success('已恢复被撤销的对话')
  } catch (e: any) {
    ElMessage.error(e?.response?.data?.error?.message || '重做失败')
  }
}

/** 确认文案按预览数据生成（文件能力/模式如实披露）。预览失败退化为通用文案。 */
async function undoConfirmText(m: AiMessage): Promise<string> {
  try {
    const data = await undoPreview(activeId.value!, m.id)
    const files = data.fileCapability === 'full' && data.files.length
      ? `，并把工作区约 ${data.files.length} 个文件还原到该消息之前`
      : '（文件不会还原）'
    const mode = data.mode === 'native' ? '' : '（将重建会话上下文）'
    return `将撤销该消息及之后 ${data.messageCount} 条对话${files}${mode}。` +
      '发送新消息后将无法重做。继续？'
  } catch {
    return '将撤销该消息及其之后的全部对话。继续？'
  }
}

async function editMessage(m: AiMessage) {
  const text = messageText(m)
  if (!activeId.value) return
  if (m.id.startsWith('local_')) { ElMessage.warning('消息还未保存，请稍后重试'); return }
  try {
    await ElMessageBox.confirm(await undoConfirmText(m), '编辑这条消息',
      { confirmButtonText: '继续', cancelButtonText: '取消', type: 'warning' })
  } catch { return }
  try {
    await store.undoFromMessage(activeId.value, m.id)
  } catch (e: any) {
    // undo 失败上抛语义（T11）：服务端拒绝时不静默——提示并中止，不回填输入框
    ElMessage.error(e?.response?.data?.error?.message || '撤销失败')
    return
  }
  input.value = text
}

/** 排队消息里的文件 part（编辑回填时把附件一起放回待发送区）。 */
function queuedMessageFiles(m: AiMessage): { name: string; path: string }[] {
  return m.content
    .filter((p): p is Extract<AiContentPart, { type: 'file' }> => p.type === 'file')
    .map(p => ({ name: p.name, path: p.path }))
}

/** 撤回一条尚未发出的排队插话（纯删除，不回到输入框）。 */
function cancelQueuedMessage(m: AiMessage) {
  const sid = activeId.value
  if (!sid) return
  if (store.cancelQueuedMessage(sid, m.id)) ElMessage.success('已撤回排队消息')
}

/** 编辑排队插话：撤回 + 文本/附件回填输入框，用户可改完再发。 */
function editQueuedMessage(m: AiMessage) {
  const sid = activeId.value
  if (!sid) return
  const item = store.cancelQueuedMessage(sid, m.id)
  if (!item) return
  const files = queuedMessageFiles(m)
  if (files.length) store.restoreAttachments(sid, files)
  input.value = item.content
  cursorPos.value = input.value.length
  void nextTick(() => composerInputEl.value?.focus())
}

async function retryMessage(m: AiMessage) {
  if (!activeId.value) return
  if (m.id.startsWith('local_')) { ElMessage.warning('消息还未保存，请稍后重试'); return }
  try {
    await ElMessageBox.confirm(await undoConfirmText(m),
      '重新生成回答', { confirmButtonText: '继续', cancelButtonText: '取消', type: 'warning' })
  } catch { return }
  try { await store.retryUserMessage(m.id) } catch { ElMessage.error('重新发送失败') }
}

// Assistant-bubble retry: find the user message that produced this answer
// and re-run it (delete from there + resend).
function previousUserMessage(m: AiMessage): AiMessage | undefined {
  const arr = messages.value
  const idx = arr.findIndex((x) => x.id === m.id)
  if (idx <= 0) return undefined
  for (let i = idx - 1; i >= 0; i--) {
    if (arr[i].role === 'user') return arr[i]
  }
  return undefined
}

async function retryAssistantMessage(m: AiMessage) {
  if (!activeId.value) return
  const userMsg = previousUserMessage(m)
  if (!userMsg) { ElMessage.warning('找不到对应的用户消息'); return }
  if (userMsg.id.startsWith('local_')) { ElMessage.warning('消息还未保存，请稍后重试'); return }
  try {
    await ElMessageBox.confirm(await undoConfirmText(userMsg),
      '重新生成回答', { confirmButtonText: '继续', cancelButtonText: '取消', type: 'warning' })
  } catch { return }
  try { await store.retryUserMessage(userMsg.id) } catch { ElMessage.error('重新发送失败') }
}

// 消息点赞/点踩（Feature A 第一档）：再点同侧清除；setFeedback 乐观更新，
// 失败自动回滚并上抛 —— 这里只负责给出错误提示。
async function onFeedback(m: AiMessage, next: 1 | -1) {
  const sid = store.activeSessionId
  if (!sid || streaming.value) return
  const rating = m.rating === next ? 0 : next
  try {
    await store.setFeedback(sid, m.id, rating)
  } catch {
    ElMessage.error('反馈保存失败')
  }
}

// 手动重新扫描「变更文件」面板。Skill 写出的新文件如果没落在某个 git 仓库里、
// 或者扫描时刚好赶在 session.idle 之前的窗口里，可能会漏 —— 给用户一个明确的
// "再扫一遍" 出口。
const changesLoading = ref(false)
async function refreshChanges() {
  if (!activeId.value) return
  changesLoading.value = true
  try {
    const ok = await store.loadChanges(activeId.value)
    // A failed/incomplete scan keeps the last good list (store guards it) —
    // tell the user so they know the panel wasn't refreshed, rather than
    // silently showing stale or empty data.
    if (ok === false) ElMessage.warning('扫描变更未完成（git 可能繁忙），已保留上次结果，请稍后重试')
  } finally { changesLoading.value = false }
}

// 工具调用面板（调试信息）2026-09-30 移至管理页 /admin/ai-batches（ToolCallsPanel + 子任务「工具调用」入口）。

// 折叠的「目录/ (N 个新文件)」条目可就地展开看里面的文件（点击懒加载）。
const expandedDirs = reactive<Record<string, { open: boolean; loading: boolean; files: ChangedFile[] }>>({})
async function toggleDir(c: ChangedFile) {
  if (!activeId.value) return
  // Read back through the reactive proxy (an assignment expression returns the
  // raw object, whose mutations wouldn't trigger updates).
  if (!expandedDirs[c.path]) expandedDirs[c.path] = { open: false, loading: false, files: [] }
  const st = expandedDirs[c.path]
  st.open = !st.open
  if (st.open && !st.files.length && !st.loading) {
    st.loading = true
    try {
      const { files } = await expandChangeDir(activeId.value, c.path)
      st.files = files
    } catch { ElMessage.error('展开目录失败') } finally { st.loading = false }
  }
}

async function send() {
  if (!canSend.value) return
  const text = input.value.trim()
  input.value = ''
  if (!activeId.value) await newSession()
  const sid = activeId.value!
  // 运行中插话只排队纯文本：/命令的执行路径是阻塞式 POST，不支持排队——
  // 命令等回合结束后再发（提示用户，避免静默把 "/xxx" 当普通文本入队）。
  if (streaming.value) {
    if (parseCommandLine(text)) {
      ElMessage.info('当前回合结束后再执行 / 命令；这条消息未入队')
      return
    }
    await store.sendUserMessage(text)
    void pinToBottom()
    return
  }
  const parsed = parseCommandLine(text)
  if (parsed) {
    const fc = findFrontendCommand(parsed.name)
    if (fc) {
      // /undo /redo 等前端命令：失败时 request 拦截器已全局 toast，
      // 这里吞掉异常保持输入不变（与 editMessage 的显式 catch 对齐），
      // 不放任 unhandled rejection（终审 M2）
      try { await fc.run(store) } catch { /* 拦截器已全局 toast；/undo 失败保持输入不变 */ }
      return
    }
    if (store.isOpencodeCommand(sid, parsed.name)) {
      try { await store.runCommand(sid, parsed.name, parsed.args) } catch { ElMessage.error('执行失败') }
      return
    }
    // unknown /xxx → fall through to a normal message
  }
  // P0：批子会话的发送收敛到批通道——终态走 continue 端点（worker 串行消费），
  // 非终态理论上进不来（canSend 已禁用 + 后端 409 兜底）。
  if (batchControlled.value) {
    ElMessage.warning('该任务正在由后台执行器控制，请等待完成或使用暂停/停止')
    input.value = text  // 还给用户，避免误删草稿
    return
  }
  if (batchTerminal.value && activeBatchInfo.value?.batchId && activeBatchInfo.value?.childId) {
    try {
      input.value = ''
      await batches.continueChild(activeBatchInfo.value.batchId, activeBatchInfo.value.childId, text)
      void pinToBottom()
    } catch { ElMessage.error('继续执行失败'); input.value = text }
    return
  }
  try { await store.sendUserMessage(text); void pinToBottom() } catch { ElMessage.error('发送失败') }
}

const compacting = ref(false)
async function onCompact() {
  if (!activeId.value || compacting.value) return
  try {
    await ElMessageBox.confirm(
      '压缩会把此前的对话历史总结成精简上下文（TUI 的 /compact），后续对话基于总结继续，原始消息仍可回看。继续？',
      '压缩上下文',
      { confirmButtonText: '压缩', cancelButtonText: '取消', type: 'warning' },
    )
  } catch { return }
  compacting.value = true
  try {
    const res = await store.compactSession(activeId.value, composerModel.value || undefined)
    ElMessage.success(res.message || '已开始压缩上下文')
  } catch (e: any) {
    ElMessage.error(e?.response?.data?.error || e?.message || '压缩失败')
  } finally {
    compacting.value = false
  }
}

function onKey(e: Event) {
  const ev = e as KeyboardEvent
  if (paletteOpen.value) {
    if (ev.key === 'ArrowDown') { ev.preventDefault(); activeIndex.value = (activeIndex.value + 1) % activePalette.value.length; return }
    if (ev.key === 'ArrowUp') { ev.preventDefault(); activeIndex.value = (activeIndex.value - 1 + activePalette.value.length) % activePalette.value.length; return }
    if (ev.key === 'Enter' || ev.key === 'Tab') { ev.preventDefault(); acceptItem(activePalette.value[activeIndex.value]); return }
  }
  if (ev.key === 'Enter' && !ev.shiftKey) { ev.preventDefault(); send() }
}
</script>

<template>
  <div class="ai-chat" :class="{ resizing: sidebarResizing }">
    <!-- 会话侧栏 -->
    <aside v-show="!sidebarHidden" class="ai-chat__sidebar" :style="{ width: sidebarWidth + 'px' }" :class="{ resizing: sidebarResizing }">
      <div class="ai-sidebar__sessions-wrap">
        <div class="ai-sidebar__toprow">
          <ElButton class="ai-chat__new" type="primary" :icon="Plus" @click="newSession">新建会话</ElButton>
          <ElButton
            class="ai-chat__sidebar-fold"
            text
            :icon="Fold"
            title="收起侧栏"
            data-test="sidebar-collapse"
            @click="sidebarHidden = true"
          />
        </div>
        <ElInput
          ref="sessionSearchEl"
          v-model="sessionQuery"
          class="ai-sidebar__search"
          size="small"
          :placeholder="sessionSearchPlaceholder"
          clearable
          :prefix-icon="Search"
          @input="onSessionSearchInput"
          @clear="clearSessionSearch"
        />
        <!-- 批任务搜索范围标签（Spec §4.2）：清除后恢复普通会话搜索 -->
        <div v-if="sessionSearchBatchId" class="ai-sidebar__search-scope">
          <ElIcon><Tickets /></ElIcon>
          <span class="ai-sidebar__search-scope-name">{{ sessionSearchBatchName || '批任务' }}</span>
          <ElIcon class="ai-sidebar__search-scope-x" title="清除范围，恢复全部会话搜索" @click="clearSearchScope"><Close /></ElIcon>
        </div>
        <ElScrollbar class="ai-chat__sessions">
          <!-- 搜索态：标题/文件名/消息内容命中结果（关键词高亮） -->
          <template v-if="sessionSearchMode">
            <div v-if="sessionSearching" class="ai-sidebar__search-hint">
              <ElIcon class="is-loading"><Loading /></ElIcon> 搜索中…
            </div>
            <template v-else>
              <div
                v-for="h in sessionHits" :key="h.id"
                class="session-item session-item--hit"
                :data-test="h.hitType === 'batch' ? 'hit-batch' : 'hit-session'"
                :class="{ active: h.id === activeId, 'is-closed': h.status === 'closed' }"
                @click="selectSearchHit(h)"
              >
                <span class="session-item__body">
                  <!-- 批任务本体命中（全量搜索）：名称 + 状态/进度，点击展开该批任务 -->
                  <template v-if="h.hitType === 'batch'">
                    <span class="session-item__title" v-html="hl(h.title)"></span>
                    <span class="session-item__batchctx">
                      <span class="session-item__batchline">
                        批任务 · 状态：{{ BATCH_CHILD_STATUS_LABEL[h.status || ''] || h.status }}
                        · 子任务：{{ h.done ?? 0 }}/{{ h.total ?? 0 }}<template v-if="h.failed"> · 失败 {{ h.failed }}</template>
                      </span>
                    </span>
                  </template>
                  <template v-else>
                    <span class="session-item__title" v-html="hl(h.title)"></span>
                    <!-- 批任务子会话命中：批次/文件/状态/命中字段上下文（Spec §4.3） -->
                    <span v-if="h.isBatchChild" class="session-item__batchctx">
                      <span class="session-item__batchline">
                        批任务：{{ h.batchName || '未命名批任务' }}
                        <template v-if="h.batchSeq != null"> · #{{ h.batchSeq }}</template>
                      </span>
                      <span v-if="h.inputFileName" class="session-item__batchline">文件：{{ h.inputFileName }}</span>
                      <span class="session-item__batchline">
                        状态：{{ BATCH_CHILD_STATUS_LABEL[h.status || ''] || h.status }}
                        · 命中：{{ BATCH_MATCH_FIELD_LABEL[h.matchField] || h.matchField }}
                      </span>
                    </span>
                    <span v-if="h.snippet" class="session-item__snippet" v-html="hl(h.snippet)"></span>
                  </template>
                </span>
              </div>
              <ElEmpty
                v-if="!sessionHits.length"
                :description="sessionSearchBatchId ? '本批任务中未找到匹配子会话' : '未找到匹配的会话或批任务'"
                :image-size="48"
              />
            </template>
          </template>

          <!-- 常规态：会话 / 批任务 / 定时任务 分组列表 -->
          <template v-else>
          <div class="ai-sidebar__section-head" @click="toggleSection('sessions')">
            <ElIcon class="caret"><ArrowRight v-if="collapsedSections.sessions" /><ArrowDown v-else /></ElIcon>
            <ElIcon class="section-icon"><ChatDotRound /></ElIcon>
            会话
            <ElButton link size="small" :icon="FolderAdd" data-test="new-group-btn"
                      @click.stop="openCreateGroup()">分组</ElButton>
          </div>
          <div v-show="!collapsedSections.sessions">
            <!-- 置顶会话：钉在列表最上方（不改分组归属，取消后回原位） -->
            <template v-if="store.pinnedSessions.length">
              <div class="pin-group__head" data-test="pinned-group-head">
                <ElIcon class="section-icon"><Star /></ElIcon>
                置顶
                <span class="pin-group__count">{{ store.pinnedSessions.length }}</span>
              </div>
              <div
                v-for="s in store.pinnedSessions" :key="s.id"
                class="session-item pinned-item"
                :class="{ active: s.id === activeId, 'is-closed': s.status === 'closed' }"
                @click="selectSession(s.id)"
              >
                <ElIcon class="pinned-item__pin"><StarFilled /></ElIcon>
                <SessionTitle class="session-item__title" :text="s.title || '新会话'" />
                <ElIcon v-if="store.isSessionRunning(s.id)" class="session-item__running is-loading" title="执行中"><Loading /></ElIcon>
                <SessionRowActions
                  :s="{ id: s.id, title: s.title, status: s.status, pinned: true }"
                  @pin="togglePin(s)" @rename="renameSession(s.id, s.title)"
                  @close="closeSessionItem(s.id)" @reopen="reopenSessionItem(s.id)"
                  @clear="clearSessionItem(s.id)" @delete="deleteSessionItem(s.id)" @export="exportSessionMarkdown(s)"
                  @move="(t: string) => onMoveCommand(t, s)" @createmove="openCreateGroup(s.id)"
                />
              </div>
            </template>
            <!-- 未分组会话（group_id 为空；已置顶的在上方置顶区） -->
            <template v-for="s in visibleUngroupedSessions" :key="s.id">
              <div
                class="session-item" :class="{ active: s.id === activeId, 'is-closed': s.status === 'closed' }"
                @click="selectSession(s.id)"
              >
                <SessionTitle class="session-item__title" :text="s.title || '新会话'" />
                <ElIcon v-if="store.isSessionRunning(s.id)" class="session-item__running is-loading" title="执行中"><Loading /></ElIcon>
                <SessionRowActions
                  :s="{ id: s.id, title: s.title, status: s.status }"
                  @pin="togglePin(s)" @rename="renameSession(s.id, s.title)"
                  @close="closeSessionItem(s.id)" @reopen="reopenSessionItem(s.id)"
                  @clear="clearSessionItem(s.id)" @delete="deleteSessionItem(s.id)" @export="exportSessionMarkdown(s)"
                  @move="(t: string) => onMoveCommand(t, s)" @createmove="openCreateGroup(s.id)"
                />
              </div>
            </template>
            <button v-if="hiddenUngroupedCount > 0" class="session-more" type="button"
                    data-test="sessions-more" @click="showMoreSessions">
              显示更多（还有 {{ hiddenUngroupedCount }} 个）
            </button>

            <!-- 自定义分组（可折叠 / 重命名 / 删除；组内会话可移出） -->
            <div v-for="g in store.groups" :key="g.id" class="cgroup">
              <div class="cgroup__head" data-test="custom-group-head"
                   @click="toggleCustomGroup(g.id)">
                <ElIcon class="caret" :class="{ open: !isCustomGroupCollapsed(g.id) }"><ArrowRight /></ElIcon>
                <ElIcon class="cgroup__icon" :data-icon="g.icon || 'Folder'"><component :is="groupIconComp(g.icon)" /></ElIcon>
                <span class="cgroup__name" :title="g.name">{{ g.name }}</span>
                <span class="cgroup__count">{{ store.groupedSessions(g.id).length }}</span>
                <span class="cgroup__actions" @click.stop>
                  <ElIcon title="重命名分组" @click="openRenameGroup(g)"><EditPen /></ElIcon>
                  <ElIcon title="删除分组（会话回到未分组）" @click="deleteGroup(g)"><Delete /></ElIcon>
                </span>
              </div>
              <div v-show="!isCustomGroupCollapsed(g.id)" class="cgroup__body">
                <div
                  v-for="s in visibleGroupSessions(g.id)" :key="s.id"
                  class="session-item cgroup__item"
                  :class="{ active: s.id === activeId, 'is-closed': s.status === 'closed' }"
                  @click="selectSession(s.id)"
                >
                  <SessionTitle class="session-item__title" :text="s.title || '新会话'" />
                  <ElIcon v-if="store.isSessionRunning(s.id)" class="session-item__running is-loading" title="执行中"><Loading /></ElIcon>
                  <SessionRowActions
                    :s="{ id: s.id, title: s.title, status: s.status }"
                    @pin="togglePin(s)" @rename="renameSession(s.id, s.title)"
                    @close="closeSessionItem(s.id)" @reopen="reopenSessionItem(s.id)"
                    @clear="clearSessionItem(s.id)" @delete="deleteSessionItem(s.id)" @export="exportSessionMarkdown(s)"
                    @move="(t: string) => onMoveCommand(t, s)" @createmove="openCreateGroup(s.id)"
                  />
                </div>
                <button v-if="hiddenGroupCount(g.id) > 0" class="session-more session-more--group"
                        type="button" data-test="group-sessions-more"
                        @click.stop="showMoreGroup(g.id)">
                  显示更多（还有 {{ hiddenGroupCount(g.id) }} 个）
                </button>
              </div>
            </div>
            <ElEmpty v-if="!sessions.length" description="暂无会话" :image-size="48" />

            <!-- 历史会话：非置顶且超过闲置阈值（动态判定；重新使用会自动回到常用列表） -->
            <div v-if="historicalSessions.length" class="history-group__head"
                 data-test="history-group-head" @click="historyCollapsed = !historyCollapsed">
              <ElIcon class="caret" :class="{ open: !historyCollapsed }"><ArrowRight /></ElIcon>
              <ElIcon class="section-icon"><Clock /></ElIcon>
              历史会话
              <span class="history-group__count">{{ historicalSessions.length }}</span>
            </div>
            <!-- v-if（非 v-show）：历史量可能很大，默认折叠时完全不渲染 -->
            <div v-if="!historyCollapsed && historicalSessions.length" class="history-group__body">
              <div
                v-for="s in historicalSessions" :key="s.id"
                class="session-item history-item"
                :class="{ active: s.id === activeId, 'is-closed': s.status === 'closed' }"
                @click="selectSession(s.id)"
              >
                <SessionTitle class="session-item__title" :text="s.title || '新会话'" />
                <ElIcon v-if="store.isSessionRunning(s.id)" class="session-item__running is-loading" title="执行中"><Loading /></ElIcon>
                <SessionRowActions
                  :s="{ id: s.id, title: s.title, status: s.status }"
                  @pin="togglePin(s)" @rename="renameSession(s.id, s.title)"
                  @close="closeSessionItem(s.id)" @reopen="reopenSessionItem(s.id)"
                  @clear="clearSessionItem(s.id)" @delete="deleteSessionItem(s.id)" @export="exportSessionMarkdown(s)"
                />
              </div>
            </div>

            <!-- 轨迹分析会话子分组（默认折叠，与普通会话分组展示） -->
            <div v-if="analysisSessions.length" class="analysis-group__head"
                 data-test="analysis-group-head" @click="analysisCollapsed = !analysisCollapsed">
              <ElIcon class="caret" :class="{ open: !analysisCollapsed }"><ArrowRight /></ElIcon>
              <ElIcon class="section-icon"><DataAnalysis /></ElIcon>
              轨迹分析
              <span class="analysis-group__count">{{ analysisSessions.length }}</span>
            </div>
            <div v-show="!analysisCollapsed" class="analysis-group__body">
              <div
                v-for="a in analysisSessions" :key="a.id"
                class="session-item analysis-item" :class="{ active: a.id === activeId }"
                :title="a.targetSessionId ? `分析目标：${a.targetSessionId}` : ''"
                @click="selectSession(a.id)"
              >
                <span class="session-item__title">{{ a.title || '轨迹分析' }}</span>
                <ElIcon v-if="store.isSessionRunning(a.id)" class="session-item__running is-loading" title="执行中"><Loading /></ElIcon>
              </div>
            </div>
          </div>

          <div class="ai-sidebar__section-head" @click="toggleSection('batches')">
            <ElIcon class="caret"><ArrowRight v-if="collapsedSections.batches" /><ArrowDown v-else /></ElIcon>
            <ElIcon class="section-icon"><Tickets /></ElIcon>
            批任务
            <ElButton link size="small" :icon="Plus" @click.stop="showCreateBatch = true">新建</ElButton>
          </div>
          <div v-show="!collapsedSections.batches">
            <BatchGroup
              v-for="b in regularBatches" :key="b.id"
              :batch="b" :active-session-id="activeId"
              @select-child="selectBatchChild"
              @search-in-batch="searchInBatch(b.id, b.name)"
            />
            <ElEmpty v-if="!regularBatches.length" description="暂无批任务" :image-size="48" />
          </div>

          <div class="ai-sidebar__section-head" @click="toggleSection('scanBatches')">
            <ElIcon class="caret"><ArrowRight v-if="collapsedSections.scanBatches" /><ArrowDown v-else /></ElIcon>
            <ElIcon class="section-icon"><Clock /></ElIcon>
            定时任务
          </div>
          <div v-show="!collapsedSections.scanBatches">
            <BatchGroup
              v-for="b in scanBatches" :key="b.id"
              :batch="b" :active-session-id="activeId"
              @select-child="selectBatchChild"
              @search-in-batch="searchInBatch(b.id, b.name)"
            />
            <ElEmpty v-if="!scanBatches.length" description="暂无定时任务" :image-size="48" />
          </div>
          </template>
        </ElScrollbar>
      </div>
    </aside>

    <!-- 侧栏拖宽手柄：向右拖动扩大导航栏宽度（160–480px，持久化） -->
    <div
      v-show="!sidebarHidden"
      class="ai-chat__sidebar-resizer"
      title="拖动调整侧栏宽度"
      @mousedown="onSidebarResizeStart"
    />

    <!-- 侧栏隐藏态的左缘展开钮 -->
    <button
      v-if="sidebarHidden"
      class="ai-chat__sidebar-reveal"
      data-test="sidebar-reveal"
      title="展开侧栏"
      @click="sidebarHidden = false"
    >
      <ElIcon><Expand /></ElIcon>
    </button>

    <!-- 对话主区 -->
    <section class="ai-chat__main">
      <div v-if="analysisTargetSid" class="ai-chat__analysis-banner" data-test="analysis-banner">
        <ElIcon><Link /></ElIcon>
        轨迹分析会话 · 原会话
        <span class="mono">{{ analysisTargetSid }}</span>
        <ElLink type="primary" @click="copyText(analysisTargetSid).then(() => ElMessage.success('已复制原会话 ID'))">复制</ElLink>
        <ElLink type="primary" href="/admin/ai-sessions" target="_blank">在会话管理中查看</ElLink>
      </div>
      <!-- 分叉血缘（fork design §2.7）：从哪条会话分叉而来，可一键跳回 -->
      <div v-if="forkLineage" class="ai-chat__analysis-banner" data-test="fork-lineage">
        <ElIcon><Share /></ElIcon>
        分叉自：{{ forkLineage.parentTitle || forkLineage.parentSessionId }}
        <ElLink type="primary" @click="openForkParent(forkLineage.parentSessionId)">打开源会话</ElLink>
      </div>
      <div v-if="activeId && store.activeStreamStatus === 'reconnecting'" class="ai-chat__reconnect">
        <ElIcon class="spin"><Loading /></ElIcon> 与服务端连接断开，正在重连…
      </div>
      <div class="ai-chat__messages-wrap">
      <ElScrollbar ref="scroller" class="ai-chat__messages" @scroll="onChatScrollAll">
        <div v-if="!activeId" class="ai-chat__welcome">
          <ElEmpty description="开启一个会话，向 AI 助手提问或上传文件">
            <ElButton type="primary" :icon="Plus" @click="newSession">开启新会话</ElButton>
          </ElEmpty>
        </div>

        <template v-else>
          <!-- 首次 adopt 前 store.messages[id] 为 undefined（空会话 adopt 后是
               []，activeMessages getter 会兜底成 []，所以这里判原始字典）：
               此区间渲染加载骨架，点击会话不再是一段空白主区 -->
          <div v-if="!store.messages[activeId!]" class="ai-chat__thread-skeleton" data-test="thread-skeleton">
            <div
              v-for="i in 4" :key="i"
              class="ai-chat__skeleton-row" :class="`ai-chat__skeleton-row--${i % 2 ? 'l' : 'r'}`"
            >
              <span class="ai-chat__skeleton-bubble" />
            </div>
            <div class="ai-chat__skeleton-hint">正在加载会话…</div>
          </div>
          <template v-else>
          <div v-if="store.hasMoreMessages[activeId]" class="ai-chat__load-older">
            <ElButton size="small" text type="primary" :loading="olderLoading" @click="loadOlder">
              加载更早消息
            </ElButton>
          </div>
          <!-- 可视区窗口哨兵：上滚接近窗口顶部时增量补渲染更早的消息 -->
          <div v-if="sentinelVisible" ref="revealSentinelRef" class="ai-chat__reveal-sentinel" data-test="reveal-sentinel" />
          <div class="ai-thread">
            <div
              v-for="vm in visibleMessages" :key="vm.m.id"
              class="msg" :class="[`msg--${vm.m.role}`, { 'msg--located': locatedMsgIdx === vm.idx || locatedMsgId === vm.m.id }]"
              :data-msg-idx="vm.idx"
              :data-msg-id="vm.m.id"
            >
              <!-- 渲染隔离：单条消息的解析/渲染全部收敛进 MessageBubble，
                   其余消息子树被 Vue 按 props 等值跳过（此前任何响应式变化
                   都会对全部消息重跑一次 3000 行组件的 render） -->
              <MessageBubble
                :message="vm.m" :session-id="activeId!" :streaming="streaming"
                :mention-files="mentionFiles" :running-code="runningCode"
                :get-versions="versionsForSeg" :fetch-subtask-messages="getSubtaskMessages"
                :on-preview="openPreview" :on-run="runArtifact"
                :on-mention-preview="onMentionPreview" :on-copy="copyMessage"
                :on-edit="editMessage" :on-retry-user="retryMessage"
                :on-retry-assistant="retryAssistantMessage" :on-feedback="onFeedback"
                :on-fork="forkFromMessage"
                :on-cancel-queued="cancelQueuedMessage"
                :on-edit-queued="editQueuedMessage"
              />
            </div>

            <!-- 思考过程：完成后自动收起 -->
            <Thinking
              v-if="reasoning"
              ref="liveThinkingRef"
              class="ai-thinking"
              :content="reasoning"
              :status="thinking ? 'thinking' : 'end'"
              :auto-collapse="true"
            />

            <!-- Show "thinking" until the assistant's first part arrives in THIS
                 turn: streaming + no reasoning visible + the latest message is
                 still the user's. The previous `.some(... hasText)` over all
                 history hid the spinner forever after the first reply. -->
            <div
              v-if="streaming && !reasoning && messages[messages.length - 1]?.role === 'user'"
              class="ai-chat__pending"
            >
              <ElIcon class="spin"><Loading /></ElIcon> 正在思考…
            </div>

            <!-- 无人值守的批子会话不渲染询问/授权气泡：设计上不允许 ask——
                 权限请求由批任务轮询自动拒绝（_reject_pending_permissions）、
                 question 由清扫自动拒绝；批子会话工作区已写 external_directory
                 allow，正常不会触发。这里的守卫挡住事件竞态下的闪现。 -->
            <QuestionCard
              v-if="pendingQuestion && !activeBatchInfo"
              :request="pendingQuestion"
              @reply="(answers) => store.answerPendingQuestion(activeId!, answers)"
              @reject="() => store.rejectPendingQuestion(activeId!)"
            />

            <!-- :key 按请求 id 重建——队列里答完一条立刻切到下一条，
                 组件内部的 busy 状态不能跨请求残留 -->
            <PermissionCard
              v-if="pendingPermission && !activeBatchInfo"
              :key="pendingPermission.id"
              :request="pendingPermission"
              :extra="pendingPermissionExtra"
              :submit="(response) => store.answerPendingPermission(activeId!, pendingPermission!.id, response)"
            />

            <!-- P0 §8.2 发送失败错误卡：保留原始输入，提供明确的重试入口 -->
            <div v-if="turnFailure" class="ai-chat__turn-failure" role="alert" data-test="turn-failure">
              <div class="ai-chat__turn-failure__head">
                <ElIcon><WarningFilled /></ElIcon>
                <span>本轮执行失败</span>
              </div>
              <div class="ai-chat__turn-failure__reason">错误原因：{{ turnFailure.message }}</div>
              <div v-if="turnFailure.content" class="ai-chat__turn-failure__content">
                {{ turnFailure.content }}
              </div>
              <div class="ai-chat__turn-failure__actions">
                <ElButton size="small" type="primary" data-test="retry-turn"
                          :disabled="streaming" @click="store.retryFailedTurn()">重试本轮</ElButton>
                <ElButton size="small" data-test="copy-error" @click="copyFailureDetail">复制错误详情</ElButton>
              </div>
            </div>

            <!-- 执行计划面板（agent 的最新 todo 快照，随 todowrite 实时刷新，
                 对齐 OpenCode TUI 把 todo 挂在侧栏持续可见的做法；会话里没有
                 todo 时整块不渲染，不占空间） -->
            <div v-if="activeTodos.length" class="ai-todos">
              <TodoListBlock :todos="todoTrace.length ? todoTrace : activeTodos"
                             @locate="locateTodoStep" />
            </div>
            <div v-for="grp in subtaskTodoGroups" :key="grp.childSid" class="ai-todos">
              <div class="ai-todos__subagent-head">
                <span class="ai-todos__subagent-name">
                  {{ grp.agent || '子代理' }}{{ grp.description ? ' · ' + grp.description : '' }}
                </span>
                <button class="ai-todos__subagent-locate" title="跳转到委托位置"
                        @click="locateSubtaskDelegate(grp)">⤓</button>
              </div>
              <TodoListBlock :todos="grp.todos!" @locate="locateSubtaskDelegate(grp)" />
            </div>

            <!-- 文件抽屉：上传文件（uploads/）与 agent 产出（根目录、outputs/ 等）
                 共用同一张卡片，每个目录一个可折叠分组；上传文件排在最前。 -->
            <div v-if="activeId && fileDrawerTotal" class="ai-outputs">
              <button
                class="ai-outputs__head" type="button"
                :title="fileDrawerCollapsed ? '展开文件' : '折叠文件'"
                :aria-expanded="!fileDrawerCollapsed"
                aria-controls="ai-outputs-groups"
                data-test="file-drawer-toggle"
                @click="fileDrawerCollapsed = !fileDrawerCollapsed"
              >
                <ElIcon class="ai-outputs__chev" :class="{ open: !fileDrawerCollapsed }"><ArrowRight /></ElIcon>
                <span class="ai-outputs__title">文件</span>
                <span class="ai-outputs__count">({{ fileDrawerTotal }})</span>
              </button>
              <div v-show="!fileDrawerCollapsed" id="ai-outputs-groups" class="ai-outputs__body">
                <div v-for="g in fileDrawerGroups" :key="g.dir" class="output-group">
                  <button class="output-group__head" type="button" @click="toggleOutputGroup(g.dir)">
                    <ElIcon class="output-group__chev" :class="{ open: !outputsCollapsed[g.dir] }"><ArrowRight /></ElIcon>
                    <span class="output-group__dir">{{ g.label }}</span>
                    <span class="output-group__count">{{ g.files.length }}</span>
                  </button>
                  <div v-show="!outputsCollapsed[g.dir]" class="output-group__body">
                    <div v-for="f in g.files" :key="f.path" class="output-file">
                      <ElIcon><Document /></ElIcon>
                      <span class="output-file__name">{{ f.name }}</span>
                      <span class="output-file__size">{{ (f.size / 1024).toFixed(1) }} KB</span>
                      <ElButton size="small" text @click="previewOutput(f)">预览</ElButton>
                      <a class="output-file__dl" :href="fileUrl(f.path)" target="_blank" rel="noopener">下载</a>
                    </div>
                  </div>
                </div>
              </div>
            </div>

            <!-- 变更文件（会话 workspace 内 git 仓库的新增/修改/删除） -->
            <div v-if="activeId" class="ai-changes">
              <div class="ai-changes__title">
                <span>变更文件 <span v-if="changes.length" class="ai-changes__count">({{ changes.length }})</span></span>
                <button
                  class="ai-changes__refresh" type="button"
                  title="重新扫描变更文件" aria-label="重新扫描变更文件"
                  :disabled="changesLoading"
                  @click="refreshChanges"
                >
                  <ElIcon :class="{ spin: changesLoading }"><Refresh /></ElIcon>
                </button>
              </div>
              <div v-if="!changes.length" class="ai-changes__empty">暂无变更（点击 🔄 重新扫描）</div>
              <template v-else>
                <div v-for="g in GROUP_META" :key="g.key" class="change-group">
                  <template v-if="groupedChanges[g.key].length">
                    <button class="change-group__head" type="button" @click="toggleGroup(g.key)">
                      <ElIcon class="change-group__chev" :class="{ open: !collapsed[g.key] }"><ArrowRight /></ElIcon>
                      <ElTag size="small" :type="g.type">{{ g.label }}</ElTag>
                      <span class="change-group__count">{{ groupedChanges[g.key].length }}</span>
                    </button>
                    <div v-show="!collapsed[g.key]" class="change-group__body">
                      <div v-for="c in groupedChanges[g.key]" :key="c.path" class="change-file">
                        <!-- 折叠目录：可点击就地展开里面的文件 -->
                        <template v-if="c.kind === 'dir'">
                          <button class="change-file__dirhead" type="button" @click="toggleDir(c)">
                            <ElIcon class="change-file__chev" :class="{ open: expandedDirs[c.path]?.open }"><ArrowRight /></ElIcon>
                            <span class="change-file__name">{{ c.path }}</span>
                            <span class="change-file__dircount">{{ c.count }} 个新文件</span>
                          </button>
                          <div v-show="expandedDirs[c.path]?.open" class="change-file__dirbody">
                            <span v-if="expandedDirs[c.path]?.loading" class="change-file__dirhint">加载中…</span>
                            <div v-for="f in (expandedDirs[c.path]?.files || [])" :key="f.path" class="change-file__row">
                              <span class="change-file__name">{{ f.path }}</span>
                              <ElButton size="small" text @click="previewChange(f)">预览</ElButton>
                              <a class="change-file__dl" :href="fileUrl(f.path)" target="_blank" rel="noopener">下载</a>
                            </div>
                          </div>
                        </template>
                        <template v-else>
                          <div class="change-file__row">
                            <span class="change-file__name">{{ c.path }}</span>
                            <template v-if="c.status !== 'deleted'">
                              <ElButton size="small" text @click="previewChange(c)">预览</ElButton>
                              <a class="change-file__dl" :href="fileUrl(c.path)" target="_blank" rel="noopener">下载</a>
                            </template>
                          </div>
                          <a
                            v-if="c.status !== 'deleted' && isImageFile(c.path)"
                            class="change-file__img" :href="fileUrl(c.path)" target="_blank" rel="noopener noreferrer"
                          >
                            <img :src="fileUrl(c.path)" :alt="c.path" />
                          </a>
                        </template>
                      </div>
                    </div>
                  </template>
                </div>
              </template>
            </div>

            <!-- 工具调用已移至右侧「工具调用」侧栏（toolPanelOpen），不占消息流 -->
          </div>
          </template>
        </template>
      </ElScrollbar>
        <button
          v-if="activeId && outlineCollapsed" type="button" class="ai-chat__outline-open"
          title="展开会话大纲" aria-label="展开会话大纲" data-test="outline-open"
          @click="toggleOutline"
        >☰</button>
        <!-- 流式自动滚动（F4）：用户上滑后出现，显示未读数；点击回到底部并恢复跟随 -->
        <transition name="jump-fade">
          <button
            v-if="activeId && !pinnedToBottom"
            type="button"
            class="ai-chat__jump-bottom"
            :title="'回到底部'"
            @click="pinToBottom"
          >
            <ElIcon><ArrowDown /></ElIcon>
            <span v-if="unreadCount" class="ai-chat__jump-badge">{{ unreadCount }}</span>
            <span class="ai-chat__jump-label">{{ unreadCount ? `${unreadCount} 条新消息` : '回到底部' }}</span>
          </button>
        </transition>
      </div>

      <!-- 工具调用面板（调试信息）已移至管理页 /admin/ai-batches 的子任务「工具调用」入口（2026-09-30） -->

      <!-- 批任务子会话：显示该批次的 Agent/模型与运行状态（普通会话由底部选择器自管） -->
      <div v-if="activeBatchInfo" class="batch-bar" :class="`batch-bar--${activeBatchInfo.status}`">
        <span class="batch-bar__status">
          <ElIcon v-if="activeBatchInfo.status === 'running'" class="spin"><Loading /></ElIcon>
          {{ batchStatusLabel(activeBatchInfo.status) }}
        </span>
        <span class="batch-bar__cfg">Agent：{{ activeBatchInfo.agent || '默认' }} · 模型：{{ activeBatchInfo.model || '默认' }}</span>
        <span v-if="activeBatchInfo.childId" class="batch-bar__id" title="点击复制子任务 ID"
              @click="copyId(activeBatchInfo.childId, '子任务')">
          子任务 ID：{{ shortId(activeBatchInfo.childId) }}
        </span>
        <span v-if="activeBatchInfo.batchId" class="batch-bar__id" title="点击复制批任务 ID"
              @click="copyId(activeBatchInfo.batchId, '批任务')">
          批任务 ID：{{ shortId(activeBatchInfo.batchId) }}
        </span>
      </div>

        <!-- SkillOpt 拟合轻量入口（2026-10-01 非目标③转正）：有拟合数据的
             批子会话显示摘要徽标，点击跳管理页 SkillOpt 看完整明细。只读，
             调试/治理主体仍在管理页。 -->
        <span v-if="fitBadge" class="batch-bar__fit" :title="`SkillOpt 拟合：${fitBadge.text}（点击查看明细）`"
              data-test="session-fit-badge" @click="gotoSkillOpt">
          <ElIcon><DataAnalysis /></ElIcon> 拟合 {{ fitBadge.score }} · {{ fitBadge.text }}
        </span>

      <!-- 用量状态条（F1）：模型 ｜ 上下文水位线 ｜ 累计 token/费用；:key 让切换
           会话时重置「稍后」静音状态。bypass 开关钮同排置于状态条左侧（spec
           2026-10-31 §2.4）：guest 不可见、批受控禁用。批子会话（含终态）
           一并禁用——continue 走批 worker 权限链（自动拒绝 asks），bypass
           对它们是误导（后端终审修复同款语义）。 -->
      <div v-if="activeId" class="status-row">
        <button
          v-if="!isGuest"
          class="bypass-toggle" :class="{ 'bypass-toggle--on': permissionMode === 'bypass' }"
          type="button" data-test="bypass-toggle"
          :disabled="batchControlled || batchTerminal"
          :title="batchControlled || batchTerminal
            ? '批任务子会话不适用 bypass 模式'
            : permissionMode === 'bypass'
              ? 'Bypass 开启：工具权限询问自动放行，点击切回确认模式'
              : 'Bypass 模式：自动放行工具权限询问（developer+，仅本会话生效）'"
          :aria-label="batchControlled || batchTerminal
            ? '批任务子会话不适用 bypass 模式'
            : `权限模式 ${permissionMode === 'bypass' ? 'bypass（自动放行）' : 'ask（逐次确认）'}`"
          @click="onToggleBypass"
        ><ElIcon><component :is="permissionMode === 'bypass' ? Unlock : Lock" /></ElIcon>
          {{ permissionMode === 'bypass' ? 'Bypass' : 'Ask' }}</button>
        <ContextStatusBar
          :key="activeId"
          :usage="activeUsage"
          :model-label="modelLabel"
          :context-limit="contextLimit"
          @compact="onCompact"
        />
      </div>

      <!-- 输入区：统一圆角卡片（Claude 风格） -->
      <div class="ai-chat__composer">
        <CommandPalette :items="activePalette" :active-index="activeIndex" :prefix="mentionToken ? '@' : '/'" @select="acceptItem" />
        <div class="composer-inner">
          <div class="composer-card" @dragover.prevent @drop="onDrop">
            <!-- 分叉作业进行中（异步复制工作区/建 OC 会话）：阶段提示 -->
            <div v-if="forkJob" class="composer-revert" data-test="fork-banner">
              <span class="composer-revert__text">
                <ElIcon class="spin"><Loading /></ElIcon> {{ forkPhaseText }}（完成后自动打开新会话）
              </span>
            </div>
            <div v-if="revertBanner && !bannerDismissed" class="composer-revert"
                 data-test="revert-banner">
              <span class="composer-revert__text">已撤销 {{ revertBanner.messageCount }}
                条消息<template v-if="revertBanner.fileCount">（还原约
                {{ revertBanner.fileCount }} 个文件）</template>，发送新消息后不可重做</span>
              <button class="composer-revert__btn" type="button" data-test="redo-btn"
                      :disabled="streaming" @click="onRedo">重做</button>
              <button class="composer-revert__close" type="button" aria-label="关闭"
                      @click="bannerDismissed = true">✕</button>
            </div>
            <div v-if="attachments.length" class="composer-attachments">
              <span v-for="a in attachments" :key="a.path" class="attach-chip">
                <ElIcon v-if="isImagePath(a.path)"><Picture /></ElIcon>
                <ElIcon v-else><Document /></ElIcon>{{ a.name }}
                <ElIcon class="attach-chip__x" @click="store.removeAttachment(a.path)"><Close /></ElIcon>
              </span>
            </div>
            <!-- bypass 自动放行流水（spec 2026-10-31 §2.4）：一问一 chip，点击整行清除 -->
            <div v-if="autoApprovedChips.length" class="auto-approved" data-test="auto-approved-chip">
              <span
                v-for="(c, i) in autoApprovedChips" :key="`${c.at}-${i}`"
                class="auto-approved__chip"
                title="bypass 模式已自动放行该权限询问；点击清除"
                @click="store.clearAutoApproved(activeId!)"
              >⚡ 已自动放行 {{ c.permission }}</span>
            </div>
            <ElInput
              ref="composerInputEl"
              v-model="input" type="textarea" :autosize="{ minRows: 1, maxRows: 8 }"
              class="composer-input"
              :placeholder="batchControlled
                ? '该任务正在由后台执行器控制，暂不能发送消息'
                : streaming
                ? 'AI 正在回复…此时发送的消息将排队，回合结束后自动发出（Enter 排队）'
                : '给 AI 助手发消息…（Enter 发送，Shift+Enter 换行）'"
              @keydown="onKey"
              @click="syncCursor"
              @keyup="syncCursor"
              @paste="onPaste"
            />
            <div class="composer-bar">
              <div class="composer-bar__left">
                <input ref="fileInputEl" type="file" multiple hidden @change="onFilesPicked" />
                <input ref="skillInput" type="file" accept=".zip" hidden @change="onSkillPicked" />
                <ElButton
                  class="composer-add" :icon="Brush" circle text
                  :disabled="streaming || !activeId" :loading="compacting"
                  aria-label="压缩上下文" title="压缩上下文（用小模型总结历史，释放上下文空间）"
                  @click="onCompact"
                />
                <ElDropdown trigger="click" @command="handleAddMenu">
                  <ElButton
                    class="composer-add" :icon="Plus" circle text
                    :loading="store.uploading"
                    aria-label="添加附件或技能" title="添加附件或技能"
                  />
                  <template #dropdown>
                    <ElDropdownMenu>
                      <ElDropdownItem command="file" :disabled="store.uploading">上传附件</ElDropdownItem>
                      <ElDropdownItem command="skill" :disabled="store.uploading">添加技能 (zip)</ElDropdownItem>
                      <ElDropdownItem command="memory" divided>我的记忆</ElDropdownItem>
                    </ElDropdownMenu>
                  </template>
                </ElDropdown>
                <!-- F9 长任务完成通知开关：系统浏览器通知 + 提示音 -->
                <ElDropdown
                  v-if="notifySupported"
                  trigger="click"
                  @command="(c: string) => c === 'browser' ? onToggleBrowserNotify() : toggleNotifySound()"
                >
                  <ElButton
                    class="composer-add" circle text
                    :icon="canBrowserNotify ? BellFilled : MuteNotification"
                    :class="{ 'composer-add--active': canBrowserNotify }"
                    :title="`长任务完成通知：系统通知${notifyBrowserOn ? '开' : '关'}`"
                    aria-label="长任务完成通知设置"
                  />
                  <template #dropdown>
                    <ElDropdownMenu>
                      <ElDropdownItem command="browser"
                        :title="notifyPermission === 'denied' ? '浏览器已拒绝权限，请到站点设置开启' : ''">
                        系统通知（切走时弹提醒）：{{ notifyBrowserOn ? '开' : '关' }}
                      </ElDropdownItem>
                      <ElDropdownItem command="sound">
                        完成提示音：{{ notifySoundOn ? '开' : '关' }}
                      </ElDropdownItem>
                    </ElDropdownMenu>
                  </template>
                </ElDropdown>
              </div>
              <div class="composer-bar__right">
                <ElSelect
                  v-if="activeId"
                  v-model="composerAgent"
                  class="composer-agent"
                  size="small"
                  placeholder="默认 Agent"
                  clearable
                  filterable
                  :loading="agentsLoading"
                  @visible-change="(v) => v && !agents.length && fetchAgents()"
                >
                  <ElOption value="" label="默认 Agent" />
                  <ElOption
                    v-for="a in agents" :key="a.name"
                    :value="a.name" :label="a.name"
                  />
                </ElSelect>
                <ModelPicker
                  v-if="activeId"
                  v-model="composerModel"
                  v-model:variant="composerVariant"
                  :models="models"
                  :default-model="defaultModel"
                  :loading="modelsLoading"
                  @open="() => !models.length && fetchModels()"
                />
                <ElButton
                  v-if="streaming"
                  class="composer-send composer-send--stop" type="danger" circle :icon="Close"
                  title="停止生成" aria-label="停止生成"
                  @click="store.abortStreaming()"
                />
                <ElButton
                  class="composer-send" type="primary" circle :icon="Top"
                  :disabled="!canSend" @click="send"
                  :title="streaming ? '排队发送（回合结束后自动发出）' : '发送'"
                  :aria-label="streaming ? '排队发送' : '发送'"
                />
              </div>
            </div>
          </div>
        </div>
      </div>
    </section>

    <!-- 会话大纲右栏：全部用户输入，点击精准定位（spec 2026-10-25-session-outline） -->
    <aside v-if="activeId && !outlineCollapsed" class="ai-chat__outline" data-test="session-outline-panel">
      <SessionOutlinePanel
        :turns="outlineTurns"
        :active-seq="activeTurnSeq"
        :located-id="locatedMsgId"
        :error="!!store.turnsError[activeId]"
        @locate="locateTurn"
        @retry="activeId && store.loadTurns(activeId)"
        @collapse="toggleOutline"
      />
    </aside>

    <!-- 制品预览面板（Claude 风格，含版本切换） -->
    <ElDrawer v-model="previewOpen" :title="preview?.filename || '预览'" direction="rtl" size="52%">
      <div class="preview-body">
        <ArtifactPreview v-if="preview" :filename="preview.filename" :versions="preview.versions" />
      </div>
    </ElDrawer>

    <!-- 变更文件 diff 预览面板（Markdown 支持渲染预览 / diff 对照双模式） -->
    <ElDrawer v-model="diffOpen" direction="rtl" size="60%">
      <template #header>
        <div class="diff-drawer__head">
          <span class="diff-drawer__title" :title="diffFile">{{ diffFile || '差异' }}</span>
          <ElRadioGroup
            v-if="diffIsMd" v-model="diffRenderMode" size="small"
            data-test="diff-mode-toggle"
          >
            <ElRadioButton value="rendered">渲染预览</ElRadioButton>
            <ElRadioButton value="diff">diff 对照</ElRadioButton>
          </ElRadioGroup>
        </div>
      </template>
      <div class="preview-body">
        <div v-if="diffLoading" class="ai-chat__pending"><ElIcon class="spin"><Loading /></ElIcon> 加载中…</div>
        <template v-else-if="diffIsMd && diffRenderMode === 'rendered'">
          <MarkdownView v-if="diffRenderContent" :text="diffRenderContent" />
          <div v-else class="diff-drawer__empty">无法加载文件内容</div>
          <div v-if="diffData?.truncated" class="diff-drawer__truncated">
            内容过大，已截断；请下载查看完整内容。
          </div>
        </template>
        <FileDiffView
          v-else-if="diffData"
          :status="diffData.status"
          :diff="diffData.diff"
          :content="diffData.content"
          :truncated="diffData.truncated"
          :filename="diffFile"
        />
        <a
          v-if="diffData && diffData.status !== 'deleted'"
          class="change-file__dl" :href="fileUrl(diffFile)" target="_blank" rel="noopener"
          style="display:inline-block;margin-top:12px"
        >下载完整文件</a>
      </div>
    </ElDrawer>

    <!-- Word/Excel/PPT/PDF 预览（产出文件 + 变更文件共用） -->
    <FilePreviewDialog v-model="officePreviewVisible" :file="officePreviewFile" />

    <!-- 批任务对话框 -->
    <CreateBatchDialog
      v-model="showCreateBatch"
      @manageTemplates="showTemplateManager = true"
      @created="async (d) => { await batches.fetchList(); batches.selectBatch(d.batch.id) }" />
    <PromptTemplateManager v-model="showTemplateManager" @apply="onApplyTemplate" />
    <MemoryManager v-model="showMemoryManager" />

    <!-- 分组新建/重命名（含图标选择） -->
    <ElDialog
      v-model="groupDialog.visible"
      :title="groupDialog.mode === 'create' ? '新建会话分组' : '编辑分组'"
      width="360px"
      data-test="group-dialog"
      @keyup.enter="submitGroupDialog"
    >
      <ElInput
        v-model="groupDialog.name"
        :maxlength="50"
        placeholder="分组名称（不超过 50 字）"
        data-test="group-name-input"
      />
      <div class="group-icon-picker" data-test="group-icon-picker">
        <button
          v-for="c in GROUP_ICON_CHOICES" :key="c.name"
          type="button" class="group-icon-picker__item"
          :class="{ active: groupDialog.icon === c.name }"
          :title="c.name"
          @click="groupDialog.icon = c.name"
        >
          <ElIcon><component :is="c.comp" /></ElIcon>
        </button>
      </div>
      <template #footer>
        <ElButton @click="groupDialog.visible = false">取消</ElButton>
        <ElButton type="primary" data-test="group-submit" @click="submitGroupDialog">
          {{ groupDialog.mode === 'create' ? '创建' : '保存' }}
        </ElButton>
      </template>
    </ElDialog>
  </div>
</template>

<style scoped lang="scss">
.ai-chat {
  display: flex;
  height: 100%;
  min-height: 0;
  position: relative;
  background: var(--el-bg-color);
  border-radius: 8px;
  overflow: hidden;
}

/* 侧栏隐藏态的左缘展开钮：贴左垂直居中的细长把手 */
.ai-chat__sidebar-reveal {
  position: absolute;
  left: 0;
  top: 50%;
  transform: translateY(-50%);
  width: 20px;
  height: 56px;
  padding: 0;
  border: 1px solid var(--el-border-color-lighter);
  border-left: none;
  border-radius: 0 8px 8px 0;
  background: var(--el-bg-color);
  color: var(--el-text-color-secondary);
  cursor: pointer;
  display: flex;
  align-items: center;
  justify-content: center;
  z-index: 5;
}

.ai-chat__sidebar-reveal:hover {
  color: var(--el-color-primary);
  background: var(--el-fill-color-light);
}

/* 侧栏顶行：新建会话 + 收起按钮 */
.ai-sidebar__toprow {
  display: flex;
  align-items: center;
  gap: 6px;
}

.ai-sidebar__toprow .ai-chat__new {
  flex: 1;
}

.ai-chat__sidebar-fold {
  flex-shrink: 0;
  padding: 6px;
  margin: 0;
}
.ai-chat__sidebar {
  /* 宽度由 sidebarWidth 响应式驱动（默认 240，可拖拽 160–480 并持久化） */
  flex-shrink: 0;
  display: flex;
  flex-direction: column;
  border-right: 1px solid var(--el-border-color-light);
  overflow: hidden;
}
.ai-chat__sidebar.resizing { user-select: none; }
.ai-chat__sidebar-resizer {
  flex: 0 0 5px;
  cursor: col-resize;
  background: transparent;
  transition: background 0.15s;
}
.ai-chat__outline {
  flex-shrink: 0;
  width: 260px;
  border-left: 1px solid var(--el-border-color-lighter);
  background: var(--el-bg-color);
  overflow: hidden;
}
.ai-chat__outline-open {
  position: absolute; top: 10px; right: 12px; z-index: 5;
  width: 28px; height: 28px; border-radius: 6px;
  border: 1px solid var(--el-border-color-lighter);
  background: var(--el-bg-color-overlay); color: var(--el-text-color-secondary);
  cursor: pointer; font-size: 14px; line-height: 1;
  &:hover { color: var(--el-color-primary); border-color: var(--el-color-primary-light-5); }
}
.ai-chat__sidebar-resizer:hover,
.ai-chat__sidebar-resizer:active { background: var(--el-color-primary-light-5); }
.ai-chat.resizing { user-select: none; cursor: col-resize; }
.ai-sidebar__section-head {
  display: flex; align-items: center; gap: 4px;
  margin: 10px 8px 4px; padding: 2px 4px; border-radius: 4px;
  /* 一级目录字号与子项（.session-item 14px）对齐，靠字重/颜色区分层级——
     此前 12px 比子项明显小，视觉不协调 */
  font-size: 14px; color: var(--el-text-color-secondary); font-weight: 600;
  cursor: pointer; user-select: none;
}
.ai-sidebar__section-head:hover { background: var(--el-fill-color-light); }
.ai-sidebar__section-head .caret { font-size: 13px; }
.ai-sidebar__section-head .section-icon { font-size: 14px; }
.ai-sidebar__section-head .el-button { margin-left: auto; font-size: 12.5px; }
.ai-sidebar__sessions-wrap {
  flex: 1;
  display: flex;
  flex-direction: column;
  min-height: 0;
  padding: 12px;
  gap: 10px;
}
.ai-chat__new { width: 100%; }
.ai-sidebar__toprow .ai-chat__new { width: auto; }
.ai-chat__sessions { flex: 1; min-height: 0; }
.ai-sidebar__search { width: 100%; }
.ai-sidebar__search-hint {
  display: flex; align-items: center; gap: 6px; justify-content: center;
  padding: 16px 8px; font-size: 13px; color: var(--el-text-color-secondary);
}
// 批任务搜索范围标签（Spec §4.2）：标注当前搜索被限定在某个批任务内
.ai-sidebar__search-scope {
  display: flex; align-items: center; gap: 5px;
  padding: 3px 8px; border-radius: 999px;
  background: var(--el-color-primary-light-9); color: var(--el-color-primary);
  font-size: 12px; width: fit-content; max-width: 100%;
  .ai-sidebar__search-scope-name {
    overflow: hidden; text-overflow: ellipsis; white-space: nowrap; max-width: 180px;
  }
  .ai-sidebar__search-scope-x { cursor: pointer; &:hover { color: var(--el-color-danger); } }
}
.session-more {
  display: block; width: 100%; margin: 2px 0 4px; padding: 6px 10px;
  border: none; border-radius: 6px; background: none; cursor: pointer;
  text-align: left; font-size: 12.5px; color: var(--el-color-primary);
  &:hover { background: var(--el-fill-color-light); }
  &--group { padding-left: 22px; }
}
.session-item {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 8px 10px;
  border-radius: 6px;
  cursor: pointer;
  font-size: 14px;
  color: var(--el-text-color-regular);
  &:hover { background: var(--el-fill-color-light); }
  &.active { background: var(--el-color-primary-light-9); color: var(--el-color-primary); }
  // 标题占满剩余空间保持靠左：space-between 下若行首多出常驻图标（置顶 ↑），
  // 标题会被摊到中间偏右；flex:1 + min-width:0 同时保证省略号在 hover 出操作区时仍生效
  &__title { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  // 「执行中」状态图标：is-loading 借 EP 全局旋转动画
  &__running {
    flex: none;
    margin-left: 4px;
    font-size: 13px;
    color: var(--el-color-primary);
  }
  &__actions { display: none; gap: 6px; .el-icon { &:hover { color: var(--el-color-primary); } } }
  &:hover &__actions { display: flex; }
  &.is-closed { opacity: 0.55; }
  // 搜索命中项：标题 + 一行摘要纵向排列
  &--hit { align-items: flex-start; }
  &__body {
    display: flex; flex-direction: column; gap: 2px;
    min-width: 0; flex: 1;
    .session-item__title { font-weight: 500; }
  }
  &__snippet {
    font-size: 12px; color: var(--el-text-color-secondary);
    overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
    mark { background: var(--el-color-warning-light-7); color: inherit; padding: 0 1px; border-radius: 2px; }
  }
  // 批任务子会话命中上下文：批任务名 / 输入文件 / 状态·命中字段（Spec §4.3）
  &__batchctx {
    display: flex; flex-direction: column; gap: 1px;
    font-size: 11.5px; color: var(--el-text-color-secondary);
  }
  &__batchline {
    overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
  }
  mark { background: var(--el-color-warning-light-7); color: inherit; padding: 0 1px; border-radius: 2px; }
}
.ai-chat__main { flex: 1; display: flex; flex-direction: column; min-width: 0; position: relative; }
// 工具调用侧栏打开：消息区右侧让位（侧栏绝对定位覆盖 main 右缘）
.ai-chat__main--toolpanel .ai-chat__messages-wrap { padding-right: 344px; }
.ai-chat__main--toolpanel .ai-chat__jump-bottom { right: 356px; }
.ai-chat__toolpanel {
  position: absolute; top: 0; right: 0; bottom: 0;
  width: 340px; z-index: 6;
  overflow-y: auto;
  border-left: 1px solid var(--el-border-color-lighter);
  background: var(--el-bg-color);
}
.ai-chat__messages-wrap { flex: 1; min-height: 0; position: relative; }
.ai-chat__messages { height: 100%; }
.ai-chat__load-older { display: flex; justify-content: center; padding: 8px 0 2px; }
/* 可视区窗口哨兵：近零高度占位，IntersectionObserver 据此增量补渲染更早消息 */
.ai-chat__reveal-sentinel { height: 1px; }
/* 会话加载骨架（首次 adopt 前的主区占位，替代空白） */
.ai-chat__thread-skeleton {
  max-width: 780px;
  margin: 0 auto;
  padding: 28px 20px 40px;
}
.ai-chat__skeleton-row {
  display: flex;
  margin-bottom: 18px;
  &--r { justify-content: flex-end; }
}
.ai-chat__skeleton-bubble {
  display: block;
  width: 62%;
  height: 28px;
  border-radius: 10px;
  background: linear-gradient(90deg, var(--el-fill-color) 25%, var(--el-fill-color-light) 37%, var(--el-fill-color) 63%);
  background-size: 400% 100%;
  animation: ai-chat-skeleton-wave 1.4s ease infinite;
}
@keyframes ai-chat-skeleton-wave {
  0% { background-position: 100% 50%; }
  100% { background-position: 0 50%; }
}
.ai-chat__skeleton-hint {
  text-align: center;
  font-size: 12px;
  color: var(--el-text-color-secondary);
  padding-top: 12px;
}
.ai-chat__welcome { height: 100%; display: flex; align-items: center; justify-content: center; }
/* 「回到底部」浮动按钮（流式自动滚动 F4） */
.ai-chat__jump-bottom {
  position: absolute; right: 20px; bottom: 16px; z-index: 20;
  display: inline-flex; align-items: center; gap: 6px;
  padding: 7px 14px; border: none; border-radius: 999px;
  background: var(--el-color-primary);
  color: var(--app-primary-contrast);  /* 暗色下主色近白 → 深字（白字不可读） */
  font-size: 13px; line-height: 1;
  box-shadow: 0 4px 12px rgba(0, 0, 0, 0.18); cursor: pointer;
  transition: background 0.15s ease, transform 0.15s ease;
  &:hover { background: var(--el-color-primary-light-3); transform: translateY(-1px); }
}
.ai-chat__jump-badge {
  display: inline-flex; align-items: center; justify-content: center;
  min-width: 18px; height: 18px; padding: 0 5px;
  border-radius: 999px; background: rgba(255, 255, 255, 0.28);
  font-size: 12px; font-weight: 600; line-height: 1;
}
.jump-fade-enter-active, .jump-fade-leave-active { transition: opacity 0.2s ease, transform 0.2s ease; }
.jump-fade-enter-from, .jump-fade-leave-to { opacity: 0; transform: translateY(8px); }
.ai-chat__reconnect {
  display: flex; align-items: center; gap: 6px;
  padding: 6px 16px; font-size: 13px;
  background: var(--el-color-warning-light-9);
  color: var(--el-color-warning-dark-2);
  border-bottom: 1px solid var(--el-color-warning-light-7);
  .spin { animation: spin 1s linear infinite; }
}

/* execution-audit：轨迹分析会话与原会话的关联横幅 */
/* 自定义会话分组 */
.cgroup__head {
  display: flex; align-items: center; gap: 6px; padding: 6px 8px 4px;
  cursor: pointer; font-size: 12.5px; color: var(--el-text-color-regular);
  border-radius: 6px; user-select: none;
  &:hover { background: var(--el-fill-color-light); }
  .caret { transition: transform .15s; color: var(--el-text-color-secondary);
           &.open { transform: rotate(90deg); } }
  .cgroup__icon { color: var(--el-text-color-secondary); flex: none; }
}
/* 移动到分组下拉菜单里的分组图标（菜单 teleport 到 body，靠 scoped 属性命中） */
.move-menu__icon { margin-right: 6px; color: var(--el-text-color-secondary); }

/* diff 抽屉头：文件名 + Markdown 渲染/diff 双模式切换 */
.diff-drawer__head {
  display: flex; align-items: center; justify-content: space-between;
  gap: 12px; min-width: 0;
}
.diff-drawer__title {
  font-size: 15px; font-weight: 600; overflow: hidden;
  text-overflow: ellipsis; white-space: nowrap;
}
.diff-drawer__empty { color: var(--el-text-color-secondary); padding: 8px 0; }
.diff-drawer__truncated {
  margin-top: 10px; padding: 6px 10px; font-size: 12px;
  color: var(--el-color-warning-dark-2);
  background: var(--el-color-warning-light-9); border-radius: 6px;
}
/* 分组图标选择器（新建/编辑分组对话框） */.group-icon-picker {
  display: grid; grid-template-columns: repeat(5, 1fr); gap: 6px; margin-top: 12px;
  &__item {
    display: flex; align-items: center; justify-content: center;
    height: 38px; border: 1px solid var(--el-border-color-lighter);
    border-radius: 6px; background: transparent; cursor: pointer;
    color: var(--el-text-color-regular);
    &:hover { border-color: var(--el-color-primary-light-5); color: var(--el-color-primary); }
    &.active {
      border-color: var(--el-color-primary); color: var(--el-color-primary);
      background: var(--el-color-primary-light-9);
    }
  }
}
.cgroup__name { font-weight: 600; overflow: hidden; text-overflow: ellipsis;
                white-space: nowrap; max-width: 55%; }
.cgroup__count { font-size: 11px; padding: 0 6px; border-radius: 8px;
  background: var(--el-fill-color); color: var(--el-text-color-secondary); }
.cgroup__actions { margin-left: auto; display: none; gap: 6px; }
.cgroup__head:hover .cgroup__actions { display: inline-flex; }
.cgroup__item { padding-left: 22px; }

/* 轨迹分析会话子分组（侧栏「会话」内，与普通会话分组展示） */
.analysis-group__head {
  display: flex; align-items: center; gap: 6px; padding: 6px 8px 4px;
  cursor: pointer; font-size: 12.5px; color: var(--el-text-color-secondary);
  border-radius: 6px; user-select: none;
  &:hover { background: var(--el-fill-color-light); }
  .caret { transition: transform .15s; color: var(--el-text-color-secondary);
           &.open { transform: rotate(90deg); } }
  .section-icon { color: var(--el-color-warning); }
}

/* 置顶会话区：标题行 + 会话行（行内常驻 ↑ 标记，hover 才亮出取消置顶） */
.pin-group__head {
  display: flex; align-items: center; gap: 6px; padding: 6px 8px 4px;
  font-size: 12.5px; color: var(--el-text-color-secondary); user-select: none;
  .section-icon { color: var(--el-color-warning); }
}
.pin-group__count { font-size: 11px; padding: 0 6px; border-radius: 8px;
  background: var(--el-fill-color); color: var(--el-text-color-secondary); }
.pinned-item__pin { color: var(--el-color-warning); flex: none; }
.pin-on { color: var(--el-color-warning); }
.analysis-group__count {
  font-size: 11px; padding: 0 6px; border-radius: 8px;
  background: var(--el-fill-color); color: var(--el-text-color-secondary);
}
.analysis-item {
  padding-left: 26px;
  .session-item__title { color: var(--el-text-color-secondary); font-size: 12.5px; }
  &.active .session-item__title { color: var(--el-color-primary); font-weight: 600; }
}

/* 历史会话系统折叠区（非置顶且超过闲置阈值；默认收起、可记忆展开） */
.history-group__head {
  display: flex; align-items: center; gap: 6px; padding: 6px 8px 4px;
  cursor: pointer; font-size: 12.5px; color: var(--el-text-color-secondary);
  border-radius: 6px; user-select: none;
  &:hover { background: var(--el-fill-color-light); }
  .caret { transition: transform .15s; color: var(--el-text-color-secondary);
           &.open { transform: rotate(90deg); } }
  .section-icon { color: var(--el-text-color-secondary); }
}
.history-group__count {
  font-size: 11px; padding: 0 6px; border-radius: 8px;
  background: var(--el-fill-color); color: var(--el-text-color-secondary);
}
.history-item .session-item__title { color: var(--el-text-color-regular); }

.ai-chat__analysis-banner {
  display: flex; align-items: center; gap: 8px;
  padding: 6px 16px; font-size: 13px;
  background: var(--el-color-primary-light-9);
  color: var(--el-color-primary-dark-2);
  border-bottom: 1px solid var(--el-color-primary-light-7);
  .mono { font-family: monospace; }
}

/* P0 §8.2 发送失败错误卡 */
.ai-chat__turn-failure {
  max-width: 780px; margin: 8px auto; padding: 10px 14px;
  border: 1px solid var(--el-color-danger-light-7);
  border-left: 3px solid var(--el-color-danger);
  border-radius: 8px;
  background: var(--el-color-danger-light-9);
  font-size: 13px;
}
.ai-chat__turn-failure__head {
  display: flex; align-items: center; gap: 6px;
  font-weight: 600; color: var(--el-color-danger);
}
.ai-chat__turn-failure__reason { margin: 6px 0 0; color: var(--el-text-color-regular); }
.ai-chat__turn-failure__content {
  margin: 6px 0 0; padding: 6px 8px;
  background: var(--el-fill-color-light);
  border-radius: 6px;
  color: var(--el-text-color-secondary);
  white-space: pre-wrap; word-break: break-word;
  max-height: 96px; overflow: auto;
}
.ai-chat__turn-failure__actions { margin-top: 8px; display: flex; gap: 8px; }

/* Claude-like document column: centered, generous whitespace */
.ai-thread {
  max-width: 780px;
  margin: 0 auto;
  padding: 28px 20px 40px;
}
.msg { margin-bottom: 24px; }
/* msg__role / queued-tag / turn-error / meta / actions / ai-bubble / msg-image
   样式已随消息气泡模板迁入 MessageBubble.vue（scoped 规则跨组件失配） */
/* User: a single gray rounded block on the right (no inner box) */
.msg--user { display: flex; flex-direction: column; align-items: flex-end; }

/* 子代理执行计划分组头 */
.ai-todos__subagent-head {
  display: flex; align-items: center; gap: 8px;
  padding: 6px 12px 0;
}
.ai-todos__subagent-name {
  flex: 1; min-width: 0;
  font-size: 12px; font-weight: 600;
  color: var(--el-color-primary);
  overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
}
.ai-todos__subagent-locate {
  flex: none; border: none; background: none; cursor: pointer;
  color: var(--el-color-primary); opacity: 0.6; padding: 0 4px;
  &:hover { opacity: 1; }
}

/* todo 面板「定位」跳转后的目标消息高亮(短脉冲后自动清除) */
@keyframes msg-locate-pulse {
  0%, 100% { background: transparent; box-shadow: none; }
  30% { background: var(--el-color-primary-light-9); box-shadow: -3px 0 0 0 var(--el-color-primary); }
}
.msg--located {
  border-radius: 8px;
  animation: msg-locate-pulse 0.8s ease-in-out 3;
}
.ai-thinking { max-width: 780px; margin: 0 auto 24px; }
/* 展开态限高内滚：数千行推理会把会话撑到几千像素高，收起按钮（块头部）
   也被顶出视野。限高后头部始终近在眼前，内容在块内滚动。 */
.ai-thinking :deep(.elx-thinking__content pre) {
  max-height: 320px;
  overflow-y: auto;
}
/* 执行计划面板：与产出/变更面板同一行节奏，卡片本身由 TodoListBlock 自带 */
.ai-todos { margin: 4px 0 24px; }
.ai-outputs {
  margin: 4px 0 24px;
  padding: 12px 14px;
  border: 1px dashed var(--el-border-color);
  border-radius: 10px;
  background: var(--el-fill-color-lighter);
  &__head {
    display: flex; align-items: center; gap: 4px;
    width: 100%; padding: 0; margin: 0; border: none; background: none;
    cursor: pointer; text-align: left; font-family: inherit;
    color: var(--el-text-color-secondary);
    &:hover .ai-outputs__title, &:hover .ai-outputs__chev { color: var(--el-color-primary); }
  }
  &__chev { transition: transform 0.15s; color: var(--el-text-color-secondary); &.open { transform: rotate(90deg); } }
  &__title { font-size: 13px; font-weight: 600; }
  &__count { font-weight: 400; font-size: 13px; }
  &__body { margin-top: 8px; }
}
.output-group { margin-bottom: 2px; }
.output-group__head {
  display: flex; align-items: center; gap: 6px;
  width: 100%; padding: 4px 0; background: none; border: none; cursor: pointer;
  color: var(--el-text-color-regular);
}
.output-group__chev { transition: transform 0.15s; color: var(--el-text-color-secondary); &.open { transform: rotate(90deg); } }
.output-group__dir {
  flex: 1; text-align: left; font-size: 13px;
  font-family: var(--el-font-family-mono, monospace);
  overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
}
.output-group__count { font-size: 12px; color: var(--el-text-color-secondary); }
.output-group__body { padding-left: 4px; }
.output-file {
  display: flex; align-items: center; gap: 8px;
  padding: 6px 8px; border-radius: 6px; text-decoration: none;
  color: var(--el-text-color-primary); font-size: 14px;
  &:hover { background: var(--el-fill-color); }
  &__name { flex: 1; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  &__size { font-size: 12px; color: var(--el-text-color-secondary); }
  &__dl { color: var(--el-color-primary); }
}
.ai-chat__pending { color: var(--el-text-color-secondary); font-size: 13px; .spin { animation: spin 1s linear infinite; } }
@keyframes spin { to { transform: rotate(360deg); } }
.file-chip, .attach-chip {
  display: inline-flex; align-items: center; gap: 4px;
  padding: 2px 8px; margin: 2px 4px 6px 0;
  background: var(--el-fill-color-light); border-radius: 4px; font-size: 13px;
}
.attach-chip__x { cursor: pointer; &:hover { color: var(--el-color-danger); } }
.batch-bar {
  max-width: 780px;
  margin: 0 auto;
  padding: 6px 14px;
  display: flex;
  align-items: center;
  gap: 12px;
  font-size: 12px;
  border-radius: 8px 8px 0 0;
  background: var(--el-fill-color-light);
  color: var(--el-text-color-secondary);
}
.batch-bar__status { font-weight: 600; display: inline-flex; align-items: center; gap: 4px; }
.batch-bar__fit {
  cursor: pointer;
  display: inline-flex;
  align-items: center;
  gap: 4px;
  color: var(--el-color-primary);
  font-size: 12px;
}
.batch-bar__fit:hover { text-decoration: underline; }
.batch-bar__id { cursor: pointer; font-family: monospace; font-size: 11px;
  color: var(--el-text-color-secondary); text-decoration: underline dotted; }
.batch-bar__id:hover { color: var(--el-color-primary); }
.batch-bar__cfg { font-family: var(--el-font-family-mono, monospace); }
.batch-bar--running { background: var(--el-color-danger-light-9); }
.batch-bar--running .batch-bar__status { color: var(--el-color-danger); }
.batch-bar--completed .batch-bar__status { color: var(--el-color-success); }
.batch-bar--failed .batch-bar__status { color: var(--el-color-danger); }
.batch-bar .spin { animation: spin 1s linear infinite; }
/* bypass 开关钮 + 用量状态条同一行（spec 2026-10-31 §2.4） */
.status-row {
  max-width: 780px;
  margin: 0 auto;
  width: 100%;
  display: flex;
  align-items: center;
  gap: 8px;
}
.status-row > .ctx-bar { flex: 1; min-width: 0; }
.bypass-toggle {
  display: inline-flex; align-items: center; gap: 4px;
  flex: none; padding: 2px 8px; font-size: 12px; line-height: 18px;
  border-radius: 10px; border: 1px solid var(--el-border-color);
  background: var(--el-fill-color-light); color: var(--el-text-color-secondary);
  cursor: pointer; white-space: nowrap;
  &:hover:not(:disabled) { color: var(--el-color-primary); border-color: var(--el-color-primary-light-5); }
  &:disabled { cursor: not-allowed; opacity: 0.5; }
}
.bypass-toggle--on {
  color: var(--el-color-warning);
  border-color: var(--el-color-warning-light-5);
  background: var(--el-color-warning-light-9);
}
.ai-chat__composer {
  padding: 8px 16px 18px;
  position: relative;
}
/* one centered column */
.composer-inner {
  max-width: 780px;
  margin: 0 auto;
}
/* unified rounded card holding attachments + input + actions (Claude-style) */
.composer-card {
  border: 1px solid var(--el-border-color);
  border-radius: 20px;
  background: var(--el-bg-color);
  padding: 10px 14px 8px;
  box-shadow: 0 1px 2px rgba(0, 0, 0, 0.04);
  transition: border-color 0.15s, box-shadow 0.15s;
}
.composer-card:focus-within {
  border-color: var(--el-color-primary);
  box-shadow: 0 0 0 3px var(--el-color-primary-light-8);
}
/* borderless input that blends into the card */
.composer-input :deep(.el-textarea__inner) {
  border: none;
  box-shadow: none !important;
  background: transparent;
  padding: 4px 4px 0;
  resize: none;
  font-size: 15px;
  line-height: 1.6;
}
/* 撤销重做横幅（undo-redo spec §2.7）：置顶提示 + 重做/关闭 */
.composer-revert {
  display: flex; align-items: center; gap: 8px;
  padding: 6px 12px; font-size: 12px;
  color: var(--el-text-color-secondary);
  border-bottom: 1px solid var(--el-border-color-lighter);
}
/* reset 浏览器按钮默认样式（T12 minor）：原生 button 自带灰底/边框，
   横幅内联按钮需显式抹掉，仅保留文本色与布局声明 */
.composer-revert__btn {
  color: var(--el-color-primary);
  background: none; border: none; cursor: pointer;
}
.composer-revert__close {
  margin-left: auto; opacity: .6;
  background: none; border: none; cursor: pointer;
}
.composer-attachments { margin-bottom: 4px; }
/* bypass 自动放行 chip 行（spec 2026-10-31 §2.4） */
.auto-approved { margin-bottom: 4px; display: flex; flex-wrap: wrap; gap: 4px; }
.auto-approved__chip {
  display: inline-flex; align-items: center;
  padding: 1px 8px; font-size: 12px; line-height: 18px; border-radius: 10px;
  background: var(--el-color-warning-light-9); color: var(--el-color-warning);
  cursor: pointer;
}
.composer-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-top: 4px;
}
.composer-bar__right { display: flex; align-items: center; gap: 10px; }
.composer-agent { width: 120px; }
.composer-add {
  color: var(--el-text-color-secondary);
  font-size: 18px;
  &:hover { color: var(--el-color-primary); background: var(--el-fill-color); }
}
.composer-add--active { color: var(--el-color-primary); }
.composer-send { font-size: 16px; }
.preview-head { display: flex; align-items: center; justify-content: space-between; width: 100%; gap: 12px;
  &__name { font-weight: 600; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  &__actions { display: flex; gap: 8px; flex-shrink: 0; }
}
.preview-body { height: 100%; overflow: auto; }
.ai-changes {
  margin: 4px 0 24px;
  padding: 12px 14px;
  border: 1px dashed var(--el-border-color);
  border-radius: 10px;
  background: var(--el-fill-color-lighter);  &__title {
    display: flex; align-items: center; gap: 6px;
    font-size: 13px; font-weight: 600; color: var(--el-text-color-secondary);
    margin-bottom: 8px;
  }
  &__count { font-weight: 400; color: var(--el-text-color-secondary); }
  &__empty { font-size: 12px; color: var(--el-text-color-secondary); padding: 4px 0; }
  &__refresh {
    margin-left: auto;
    display: inline-flex; align-items: center; justify-content: center;
    width: 22px; height: 22px;
    padding: 0;
    background: transparent;
    border: none;
    color: var(--el-text-color-secondary);
    cursor: pointer;
    border-radius: 4px;
    .spin { animation: spin 0.8s linear infinite; }
    &:hover:not(:disabled) {
      background: var(--el-fill-color);
      color: var(--el-color-primary);
    }
    &:disabled { opacity: 0.5; cursor: not-allowed; }
  }
}
.change-group { margin-bottom: 4px; }
.change-group__head {
  display: flex; align-items: center; gap: 6px;
  width: 100%; padding: 4px 0; background: none; border: none; cursor: pointer;
  color: var(--el-text-color-regular);
}
.change-group__chev { transition: transform 0.15s; color: var(--el-text-color-secondary); &.open { transform: rotate(90deg); } }
.change-group__count { font-size: 12px; color: var(--el-text-color-secondary); }
.change-group__body { padding-left: 4px; }
.change-file {
  display: flex; flex-direction: column; gap: 6px;
  padding: 6px 8px; border-radius: 6px; font-size: 14px;
  /* 显式主文本色：无 color 时会继承 body 的浅色模式编译色 #303133，
     深色模式下深字配深底几乎不可见（与 .output-file 同一修法） */
  color: var(--el-text-color-primary);
  &:hover { background: var(--el-fill-color); }
  &__row { display: flex; align-items: center; gap: 8px; }
  &__name { flex: 1; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-family: var(--el-font-family-mono, monospace); }
  &__dl { color: var(--el-color-primary); text-decoration: none; font-size: 13px; }
  &__dircount { color: var(--el-text-color-secondary); font-size: 12px; white-space: nowrap; }
  &__dirhead {
    display: flex; align-items: center; gap: 8px; width: 100%;
    background: none; border: none; padding: 0; cursor: pointer; color: inherit; text-align: left;
  }
  &__chev { transition: transform 0.15s; &.open { transform: rotate(90deg); } }
  &__dirbody { padding-left: 18px; }
  &__dirhint { color: var(--el-text-color-secondary); font-size: 12px; }
  &__img {
    display: block;
    margin-left: 0;
    text-decoration: none;
    img {
      display: block;
      max-width: 100%; max-height: 240px;
      border: 1px solid var(--el-border-color); border-radius: 6px;
      background: var(--el-bg-color);
    }
  }
}

// ---- 工具调用卡片（agent_tool_calls 账本时间线；侧栏内自适应铺满） ----
.composer-add--active { color: var(--el-color-primary); background: var(--el-color-primary-light-8); }
.ai-toolcalls {
  padding: 12px 14px;
  background: var(--el-fill-color-lighter);
  min-height: 100%;
  box-sizing: border-box;
  &__title {
    display: flex; align-items: center; gap: 6px;
    font-size: 13px; font-weight: 600; color: var(--el-text-color-secondary);
    margin-bottom: 8px;
  }
  &__count { font-weight: 400; color: var(--el-text-color-secondary); }
  &__bar { margin-bottom: 8px; }
  &__empty { font-size: 12px; color: var(--el-text-color-secondary); padding: 4px 0; }
  &__refresh {
    margin-left: auto;
    display: inline-flex; align-items: center; justify-content: center;
    width: 22px; height: 22px;
    padding: 0;
    background: transparent;
    border: none;
    color: var(--el-text-color-secondary);
    cursor: pointer;
    &:hover { color: var(--el-color-primary); }
    .spin { animation: ai-spin 1s linear infinite; }
  }
  &__list { display: flex; flex-direction: column; gap: 4px; }
}
.toolcall {
  padding: 5px 8px;
  border: 1px solid var(--el-border-color-lighter);
  border-radius: 6px;
  background: var(--el-bg-color);
  cursor: pointer;
  &:hover { border-color: var(--el-color-primary-light-5); }
  &__row { display: flex; align-items: center; gap: 8px; min-width: 0; }
  &__time {
    flex: 0 0 auto;
    font-family: var(--el-font-family, monospace);
    font-size: 11px; color: var(--el-text-color-secondary);
  }
  &__tool { flex: 0 0 auto; }
  &__agent {
    flex: 0 0 auto;
    font-size: 11px; color: var(--el-text-color-secondary);
    &--sub { color: var(--el-color-primary); font-weight: 600; }
  }
  &__state {
    margin-left: auto; flex: 0 0 auto;
    font-size: 11px; color: var(--el-text-color-secondary);
  }
  &[data-state='running'] &__state { color: var(--el-color-warning); }
  &[data-state='error'] &__state { color: var(--el-color-danger); }
  &__args-preview {
    margin-top: 3px;
    font-size: 11px; color: var(--el-text-color-secondary);
    white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
  }
  &__args {
    margin-top: 4px; padding: 6px 8px;
    font-family: var(--el-font-family, monospace);
    font-size: 11px; white-space: pre-wrap; word-break: break-all;
    max-height: 220px; overflow-y: auto;
    background: var(--el-fill-color-light);
    border-radius: 4px;
  }
}
</style>
