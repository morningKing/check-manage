<script setup lang="ts">
/**
 * 外部任务会话接管页（公开页面，无 AppLayout 壳）
 *
 * 通过链接参数 ?t=<token> 免登录访问批量任务的会话：
 * - token 只存在于链接与内存中，绝不写入 localStorage
 * - 顶栏展示批次信息与子任务状态徽标；子任务 pending/running 时输入禁用
 * - 执行明显偏差时可「中断任务」（两段确认）：协作式取消由 worker 数秒内
 *   收口落 cancelled，之后可直接发纠正消息在原会话上续跑
 * - 消息区每 3s 轮询刷新，页面不可见（document.hidden）时暂停；连续失败
 *   亮「连接中断」横幅，顶栏常驻手动刷新
 * - 发送走乐观 UI：先本地出「发送中…」气泡，worker 落库后对账移除，
 *   连续多轮未出现则标记「未确认送达」
 * - 滚动复用 useChatScroll 贴底门控：上翻回看历史不被轮询拽回底部
 * - 409（子任务执行中拒绝写入）→ 输入区上方内联警告；404/网络错 → 整页
 *   错误卡（草稿保留，可重新加载）
 */
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import MarkdownView from '@/components/ai-chat/MarkdownView.vue'
import { useChatScroll } from '@/composables/useChatScroll'
import {
  cancelTakeoverSession,
  getTakeoverMessages,
  getTakeoverSession,
  sendTakeoverMessage,
  type TakeoverMessage,
  type TakeoverSessionInfo,
} from '@/api/takeover'

const route = useRoute()
const token = String(route.query.t || '')

const POLL_MS = 3000
const BUSY_STATUSES = ['pending', 'running']
// 连续失败多少轮后亮「连接中断」横幅：单次抖动静默，第 2 轮才提示
const DISCONNECT_THRESHOLD = 2
// 乐观消息连续多少轮未在服务端消息中现身 → 标记「未确认送达」
// （后端 continue_child 只置 continue_prompt，worker 领取后才落库，
// fast-fail 场景可能永不落库——保留原文供复制重发，不吞用户输入）
const PENDING_CONFIRM_POLLS = 3
// 与后端 server/routes/external_takeover.py 的 MAX_PROMPT_CHARS 对齐
const MAX_PROMPT_CHARS = 20000
// 链接过期预警分级（分钟）
const EXPIRE_WARN_MIN = 60
const EXPIRE_SOON_MIN = 10
// 内部 part（reasoning/工具调用/子代理）默认折叠；本行以下为截断兜底
const BODY_TRUNCATE = 2000
const INPUT_SNIPPET = 120

const STATUS_META: Record<string, { label: string; cls: string }> = {
  pending: { label: '排队', cls: 'is-pending' },
  running: { label: '执行中', cls: 'is-running' },
  paused: { label: '已暂停（可接管）', cls: 'is-paused' },
  completed: { label: '已完成', cls: 'is-completed' },
  failed: { label: '失败', cls: 'is-failed' },
  cancelled: { label: '已取消', cls: 'is-cancelled' },
  needs_review: { label: '待复核', cls: 'is-needs-review' },
}

const loading = ref(true)
const loadError = ref('')
const retrying = ref(false)
const session = ref<TakeoverSessionInfo | null>(null)
const messages = ref<TakeoverMessage[]>([])
const childStatus = ref('')
const totalCount = ref(0)
const truncated = ref(false)
const draft = ref('')
const sending = ref(false)
const conflictMsg = ref('')
const cancelArmed = ref(false)
const cancelling = ref(false)
const cancelNotice = ref('')
const listEl = ref<HTMLElement | null>(null)
const pollFailures = ref(0)
const polling = ref(false)
const now = ref(Date.now())

// 乐观发送：202 后先本地出气泡，服务端落库后对账移除
interface PendingSend { id: string; text: string; polls: number; unconfirmed: boolean }
const pendingSends = ref<PendingSend[]>([])

let pollTimer: ReturnType<typeof setInterval> | null = null
let disarmTimer: ReturnType<typeof setTimeout> | null = null
let nowTimer: ReturnType<typeof setInterval> | null = null

const status = computed(() => childStatus.value || session.value?.childStatus || '')
const busy = computed(() => BUSY_STATUSES.includes(status.value))
const statusMeta = computed(() => STATUS_META[status.value] || { label: status.value || '未知', cls: 'is-unknown' })
// 只读模式（2026-11-19）：readonly 令牌——发送/中断被后端 403，前端冻结
// 输入框并隐藏中断按钮；会话查看（纯读）不受影响。
const readonlyMode = computed(() => session.value?.mode === 'readonly')
const disconnected = computed(() => pollFailures.value >= DISCONNECT_THRESHOLD)
const draftLen = computed(() => draft.value.length)
const draftOverLimit = computed(() => draftLen.value > MAX_PROMPT_CHARS)

const visibleMessages = computed(() => messages.value.filter((m) => m.role === 'user' || m.role === 'assistant'))

// ---------------------------------------------------------------------------
// 内部过程折叠面板：reasoning / 工具调用 / 子代理 part 不再是一行死标记，
// 而是「内部过程 N 项」可点开的只读面板（对外安全边界：数据本就在 payload
// 里，折叠只在前端；点开是访客的显式动作）。
// ---------------------------------------------------------------------------
interface InternalItem { kind: 'tool' | 'reasoning' | 'subtask' | 'other'; title: string; body?: string; meta?: string }
interface AssistantSegment { kind: 'text' | 'internal'; text: string; items?: InternalItem[] }

const expandedInternal = ref<Set<string>>(new Set())

function toggleInternal(id: string) {
  const next = new Set(expandedInternal.value)
  if (next.has(id)) next.delete(id)
  else next.add(id)
  expandedInternal.value = next
}

function truncate(text: string, max: number): string {
  return text.length > max ? `${text.slice(0, max)}…（截断）` : text
}

/** tool_use part → 面板条目：标题=工具名·命令/参数摘要，正文=result（无则 input 摘要） */
function toolItem(p: any): InternalItem {
  const input = p?.input && typeof p.input === 'object' ? JSON.stringify(p.input, null, 1) : ''
  const t = p?.title != null ? String(p.title) : ''
  const head = t && t !== p?.name
    ? `${p?.name ?? 'tool'} · ${truncate(t, INPUT_SNIPPET)}`
    : String(p?.name ?? 'tool')
  const metaBits: string[] = []
  if (p?.status) metaBits.push(String(p.status))
  if (p?.durationMs != null) metaBits.push(`${p.durationMs}ms`)
  const raw = typeof p?.result === 'string' && p.result ? p.result : (input || '(无输出)')
  return { kind: 'tool', title: head, body: truncate(raw, BODY_TRUNCATE), meta: metaBits.join(' · ') }
}

/** 把内部 part 序列化为只读条目；未知类型兜底为 JSON 摘要 */
function internalItems(parts: any[]): InternalItem[] {
  const out: InternalItem[] = []
  for (const p of parts) {
    const type = typeof p === 'string' ? 'text' : String(p?.type ?? 'text')
    if (type === 'text') continue
    if (type === 'reasoning') {
      const text = typeof p === 'string' ? p : String(p?.text ?? '')
      if (text) out.push({ kind: 'reasoning', title: '思考', body: truncate(text, BODY_TRUNCATE) })
    } else if (type === 'tool_use') {
      out.push(toolItem(p))
    } else if (type === 'subtask_use') {
      out.push({
        kind: 'subtask',
        title: `子代理 ${p?.agent ?? ''}：${p?.description ?? ''}`,
        meta: p?.status ? String(p.status) : undefined,
      })
    } else {
      out.push({
        kind: 'other',
        title: type,
        body: truncate(JSON.stringify(p, null, 1), 400),
      })
    }
  }
  return out
}

/** assistant 分段：text 段走 MarkdownView；一条消息的全部内部 part 归并为
 *  一个折叠面板，置于首个内部 part 出现的位置（面板内保持原始顺序） */
function assistantSegments(m: TakeoverMessage): AssistantSegment[] {
  const content = m.content
  if (typeof content === 'string') return [{ kind: 'text', text: content }]
  if (!Array.isArray(content)) return [{ kind: 'text', text: content == null ? '' : String(content) }]
  const items: InternalItem[] = []
  const out: AssistantSegment[] = []
  for (const part of content) {
    const type = typeof part === 'string' ? 'text' : String(part?.type ?? 'text')
    if (type === 'text') {
      const text = typeof part === 'string' ? part : String(part?.text ?? '')
      if (text) out.push({ kind: 'text', text })
    } else {
      if (!out.some((s) => s.kind === 'internal')) {
        out.push({ kind: 'internal', text: '', items })
      }
      items.push(...internalItems([part]))
    }
  }
  return out
}

/** 渲染列表 = 服务端消息 + 未对账的乐观气泡（带「发送中…/未确认送达」徽标） */
type RenderMessage = TakeoverMessage & { pending?: boolean; unconfirmed?: boolean }
const renderMessages = computed<RenderMessage[]>(() => [
  ...visibleMessages.value,
  ...pendingSends.value.map((p) => ({
    id: p.id,
    role: 'user',
    content: p.text,
    createdAt: null,
    pending: true,
    unconfirmed: p.unconfirmed,
  })),
])

// 智能滚动（复用主视图的贴底门控）：上翻回看历史时不被轮询拽回底部
const { unread, onScroll, onNewMessage, onStreamDelta, pinToBottom } =
  useChatScroll(() => listEl.value)

/** 链接有效期分级提示：默认灰字，<60min 琥珀、<10min/已过期红色 */
const expiresInfo = computed(() => {
  const exp = session.value?.expiresAt
  if (!exp) return null
  const t = new Date(exp).getTime()
  if (Number.isNaN(t)) return null
  const remainMin = Math.floor((t - now.value) / 60000)
  if (remainMin <= 0) return { text: '链接已过期', cls: 'is-expired' }
  if (remainMin < EXPIRE_SOON_MIN) return { text: `链接将于 ${formatTime(exp)} 过期`, cls: 'is-expired' }
  if (remainMin < EXPIRE_WARN_MIN) return { text: `链接将于 ${formatTime(exp)} 过期`, cls: 'is-expiring' }
  return { text: `有效期至 ${formatTime(exp)}`, cls: '' }
})

// 消息区滚动联动：条数增加 → 新消息门控（贴底跟随 / 记未读）；
// 末条内容增长（worker 落库补全长回复）→ 流式增量语义
const msgCount = computed(() => visibleMessages.value.length)
const lastMsgLen = computed(() => {
  const list = visibleMessages.value
  return list.length ? partsText(list[list.length - 1].content).length : 0
})

/** user 气泡纯文本：content 为 parts 时取各段 text 拼接 */
function partsText(content: TakeoverMessage['content']): string {
  if (typeof content === 'string') return content
  if (Array.isArray(content)) {
    return content.map((p: any) => (typeof p === 'string' ? p : String(p?.text ?? ''))).join('')
  }
  return content == null ? '' : String(content)
}

/** request.ts 对非 2xx reject 的是 axios error，payload 可能是 {error:{code,message}} 或 {message} */
function extractError(err: any): { status: number; message: string } {
  const status = Number(err?.response?.status) || 0
  const raw = err?.response?.data?.error
  const message =
    (typeof raw === 'string' ? raw : raw?.message)
    || err?.response?.data?.message
    || err?.message
    || '请求失败'
  return { status, message }
}

function applyMessages(payload: { childStatus?: string; messages?: TakeoverMessage[]; total?: number; truncated?: boolean }) {
  messages.value = Array.isArray(payload?.messages) ? payload.messages : []
  if (payload?.childStatus) childStatus.value = payload.childStatus
  if (typeof payload?.total === 'number') totalCount.value = payload.total
  truncated.value = !!payload?.truncated
  reconcilePending()
}

/** 乐观气泡对账：服务端出现同文 user 消息即移除本地副本；仍未对上的累计等待轮数 */
function reconcilePending() {
  if (!pendingSends.value.length) return
  const serverTexts = new Set(
    messages.value.filter((m) => m.role === 'user').map((m) => partsText(m.content)),
  )
  pendingSends.value = pendingSends.value.filter((p) => !serverTexts.has(p.text))
  for (const p of pendingSends.value) {
    p.polls += 1
    p.unconfirmed = p.unconfirmed || p.polls >= PENDING_CONFIRM_POLLS
  }
}

function formatTime(v?: string | null): string {
  if (!v) return ''
  return String(v).replace('T', ' ').slice(0, 16)
}

/** 消息时间戳：对话内无需年份，显示 MM-DD HH:mm */
function formatMsgTime(v?: string | null): string {
  if (!v) return ''
  return String(v).replace('T', ' ').slice(5, 16)
}

/** 整页错误卡（404 / 网络错等不可恢复情形），同时停掉轮询。草稿是独立
 *  ref，此处不清空——错误卡上提示已保留并提供重新加载 */
function handleFatal(message: string) {
  stopPolling()
  loadError.value = message || '链接无效或已过期'
}

async function poll() {
  if (!token || document.hidden) return
  polling.value = true
  try {
    applyMessages(await getTakeoverMessages(token))
    pollFailures.value = 0
  } catch (err) {
    // 会话不存在/已过期 → 整页错误卡；其余（网络抖动、5xx 等）累计失败
    // 计数，连续 2 轮亮「连接中断」横幅，恢复后自动清除
    const { status: code } = extractError(err)
    if (code === 404) handleFatal('链接无效或已过期')
    else pollFailures.value += 1
  } finally {
    polling.value = false
  }
}

async function load() {
  if (!token) {
    loading.value = false
    loadError.value = '链接无效或已过期'
    return
  }
  try {
    const [info, payload] = await Promise.all([getTakeoverSession(token), getTakeoverMessages(token)])
    session.value = info
    applyMessages({
      childStatus: payload?.childStatus || info.childStatus,
      messages: payload?.messages,
      total: payload?.total,
      truncated: payload?.truncated,
    })
    loading.value = false
    startPolling()
    void pinToBottom()
  } catch (err) {
    loading.value = false
    const { status: code, message } = extractError(err)
    handleFatal(code === 404 ? '链接无效或已过期' : message)
  }
}

/** 错误卡上的重新加载：重走完整 load（救偶发误判的不可恢复分类） */
async function retryLoad() {
  if (retrying.value) return
  retrying.value = true
  loadError.value = ''
  loading.value = true
  try {
    await load()
  } finally {
    retrying.value = false
  }
}

function startPolling() {
  stopPolling()
  pollTimer = setInterval(() => { void poll() }, POLL_MS)
}

function stopPolling() {
  if (pollTimer !== null) {
    clearInterval(pollTimer)
    pollTimer = null
  }
}

function onVisibilityChange() {
  if (!document.hidden) void poll()
}

/** 顶栏手动刷新 / 断线横幅「立即重试」：当场拉一轮 */
function onManualRefresh() {
  void poll()
}

async function send() {
  const text = draft.value.trim()
  if (readonlyMode.value) return   // 只读模式：输入区已禁用，此处双保险
  if (!text || busy.value || sending.value || loading.value || loadError.value || draftOverLimit.value) return
  conflictMsg.value = ''
  sending.value = true
  try {
    await sendTakeoverMessage(token, text)
    draft.value = ''
    // 乐观 UI：先本地出「发送中…」气泡并滚底，落库后由 reconcilePending 对账移除
    pendingSends.value.push({
      id: `pending-${Date.now()}-${pendingSends.value.length}`,
      text,
      polls: 0,
      unconfirmed: false,
    })
    await poll()
    void pinToBottom()
  } catch (err) {
    const { status: code, message } = extractError(err)
    if (code === 404) handleFatal('链接无效或已过期')
    else conflictMsg.value = message
  } finally {
    sending.value = false
  }
}

function onEnterKey() { void send() }

// ---------------------------------------------------------------------------
// 中断任务：两段确认（首次点击只武装按钮，4s 内再点才真正发请求），避免
// 公开页上一次误触就把执行中的任务打断。中断后轮询会把徽标刷成「已取消」，
// 输入随即恢复——纠正闭环由用户直接继续发消息完成。
// ---------------------------------------------------------------------------
const cancelLabel = computed(() =>
  cancelling.value ? '中断中…' : (cancelArmed.value ? '再点一次确认中断' : '中断任务'))

function disarmCancel() {
  cancelArmed.value = false
  if (disarmTimer !== null) {
    clearTimeout(disarmTimer)
    disarmTimer = null
  }
}

async function onCancelClick() {
  if (readonlyMode.value) return   // 只读模式：无中断按钮，双保险
  if (cancelling.value || loading.value || loadError.value) return
  if (!cancelArmed.value) {
    cancelArmed.value = true
    if (disarmTimer !== null) clearTimeout(disarmTimer)
    disarmTimer = setTimeout(disarmCancel, 4000)
    return
  }
  disarmCancel()
  cancelling.value = true
  conflictMsg.value = ''
  try {
    await cancelTakeoverSession(token)
    cancelNotice.value = '已请求中断，正在停止当前执行，稍后可发送纠正消息。'
  } catch (err) {
    const { status: code, message } = extractError(err)
    if (code === 404) handleFatal('链接无效或已过期')
    else conflictMsg.value = message
  } finally {
    cancelling.value = false
  }
}

// 状态离开 busy（worker 已收口为 cancelled/completed/…）后清掉中断提示；
// 又回到 busy（纠正消息触发的下一轮）则不残留旧文案
watch(busy, (isBusy) => {
  if (!isBusy) cancelNotice.value = ''
})

// 消息区滚动联动（替代旧的强制拽底）：条数增加 → 新消息门控；末条增长 → 流式增量
watch(msgCount, (n, o) => {
  if (o !== undefined && n > o) onNewMessage()
})
watch(lastMsgLen, () => onStreamDelta())

onMounted(() => {
  document.addEventListener('visibilitychange', onVisibilityChange)
  // 过期倒计时节拍：30s 精度足够（分级阈值是 60/10 分钟）
  nowTimer = setInterval(() => { now.value = Date.now() }, 30_000)
  void load()
})

onUnmounted(() => {
  stopPolling()
  if (disarmTimer !== null) clearTimeout(disarmTimer)
  if (nowTimer !== null) clearInterval(nowTimer)
  document.removeEventListener('visibilitychange', onVisibilityChange)
})
</script>

<template>
  <div class="takeover-page">
    <div v-if="loading" class="takeover-card takeover-card--flat">
      <p class="takeover-state">加载中…</p>
    </div>

    <div v-else-if="loadError" class="takeover-card takeover-card--flat takeover-error" data-test="error-card">
      <div class="takeover-error__icon">!</div>
      <p class="takeover-error__title">{{ loadError }}</p>
      <p class="takeover-error__hint">请确认链接是否完整，或联系任务发起人重新获取。</p>
      <p v-if="draft.trim()" class="takeover-error__draft" data-test="draft-kept">
        输入草稿已保留（{{ draft.trim().length }} 字），恢复后可继续发送。
      </p>
      <button
        class="takeover-error__retry"
        type="button"
        data-test="retry-btn"
        :disabled="retrying"
        @click="retryLoad"
      >{{ retrying ? '重新加载中…' : '重新加载' }}</button>
    </div>

    <div v-else class="takeover-card">
      <header class="takeover-topbar">
        <div class="takeover-topbar__main">
          <h1 class="takeover-topbar__title">{{ session?.title || session?.batchName || '任务会话接管' }}</h1>
          <p class="takeover-topbar__meta">
            <span class="takeover-topbar__batch">{{ session?.batchName }}</span>
            <span v-if="session?.batchSeq != null" class="takeover-topbar__seq">#{{ session?.batchSeq }}</span>
            <span v-if="session?.inputFile" class="takeover-topbar__file">输入文件：{{ session?.inputFile }}</span>
          </p>
        </div>
        <div class="takeover-topbar__side">
          <div class="takeover-topbar__badges">
            <span class="takeover-badge" :class="`takeover-badge--${statusMeta.cls.replace('is-', '')}`">{{ statusMeta.label }}</span>
            <button
              class="takeover-refresh"
              type="button"
              data-test="refresh-btn"
              :class="{ 'is-busy': polling }"
              aria-label="刷新消息"
              :disabled="polling"
              @click="onManualRefresh"
            ><span class="takeover-refresh__icon" aria-hidden="true"></span>刷新</button>
          </div>
          <span v-if="expiresInfo" class="takeover-topbar__expires" :class="expiresInfo.cls">{{ expiresInfo.text }}</span>
        </div>
      </header>

      <div v-if="disconnected" class="takeover-disconnect" data-test="disconnect-banner">
        <span>连接中断，正在自动重试…</span>
        <button type="button" data-test="retry-now-btn" @click="onManualRefresh">立即重试</button>
      </div>

      <div class="takeover-messages-wrap">
        <div ref="listEl" class="takeover-messages" data-test="messages" @scroll.passive="onScroll">
          <p v-if="truncated" class="takeover-messages__truncated" data-test="truncated-hint">
            仅显示最近 {{ visibleMessages.length }} 条，共 {{ totalCount }} 条
          </p>
          <p v-if="!renderMessages.length" class="takeover-messages__empty">暂无消息，请在下方输入并发送。</p>
          <template v-for="m in renderMessages" :key="m.id">
            <div v-if="m.role === 'user'" class="msg msg--user">
              <span
                v-if="m.pending"
                class="msg__pending"
                :class="{ 'is-unconfirmed': m.unconfirmed }"
                data-test="pending-badge"
              >{{ m.unconfirmed ? '未确认送达' : '发送中…' }}</span>
              <div class="msg__bubble">{{ partsText(m.content) }}</div>
              <span v-if="m.createdAt" class="msg__time">{{ formatMsgTime(m.createdAt) }}</span>
            </div>
            <div v-else class="msg msg--assistant">
              <div class="msg__bubble">
                <template v-for="(seg, i) in assistantSegments(m)" :key="i">
                  <MarkdownView v-if="seg.kind === 'text'" :text="seg.text" class="msg__md" />
                  <div v-else class="msg__internal" data-test="internal-panel">
                    <button
                      class="msg__internal-toggle"
                      type="button"
                      @click="toggleInternal(m.id)"
                    >
                      <span
                        class="msg__internal-chevron"
                        :class="{ 'is-open': expandedInternal.has(m.id) }"
                        aria-hidden="true"
                      ></span>
                      内部过程 {{ seg.items?.length ?? 0 }} 项
                    </button>
                    <div v-if="expandedInternal.has(m.id)" class="msg__internal-body" data-test="internal-body">
                      <div
                        v-for="(item, j) in seg.items"
                        :key="j"
                        class="internal-item"
                        :class="`internal-item--${item.kind}`"
                      >
                        <p class="internal-item__head">
                          <span class="internal-item__title">{{ item.title }}</span>
                          <span v-if="item.meta" class="internal-item__meta">{{ item.meta }}</span>
                        </p>
                        <pre v-if="item.body" class="internal-item__body">{{ item.body }}</pre>
                      </div>
                    </div>
                  </div>
                </template>
              </div>
              <span v-if="m.createdAt" class="msg__time">{{ formatMsgTime(m.createdAt) }}</span>
            </div>
          </template>
        </div>
        <button
          v-if="unread > 0"
          class="takeover-jump"
          type="button"
          data-test="jump-latest"
          @click="pinToBottom"
        >↓ {{ unread }} 条新消息</button>
      </div>

      <div class="takeover-composer" :data-mode="readonlyMode ? 'readonly' : 'full'">
        <p v-if="readonlyMode" class="takeover-composer__warning" data-test="readonly-hint">
          只读模式：本链接仅支持查看会话内容，无法接管操作。
        </p>
        <p v-if="conflictMsg" class="takeover-composer__warning" data-test="conflict-warning">{{ conflictMsg }}</p>
        <p v-if="cancelNotice" class="takeover-composer__notice" data-test="cancel-notice">{{ cancelNotice }}</p>
        <div v-if="busy && !readonlyMode" class="takeover-composer__busy" data-test="busy-hint">
          <span class="takeover-composer__hint">任务执行中，暂不能发送新消息。</span>
          <button
            class="takeover-composer__stop"
            :class="{ 'is-armed': cancelArmed }"
            type="button"
            data-test="stop-btn"
            aria-label="中断任务"
            :disabled="cancelling"
            @click="onCancelClick"
          >{{ cancelLabel }}</button>
        </div>
        <div class="takeover-composer__row">
          <div class="takeover-composer__inputwrap">
            <textarea
              v-model="draft"
              class="takeover-composer__input"
              :disabled="readonlyMode || busy || sending"
              rows="2"
              :placeholder="readonlyMode ? '只读模式，无法输入消息' : '输入消息，Enter 发送'"
              @keydown.enter.exact.prevent="onEnterKey"
            />
            <p
              class="takeover-composer__count"
              data-test="char-count"
              :class="{ 'is-warn': !draftOverLimit && draftLen > MAX_PROMPT_CHARS * 0.9, 'is-over': draftOverLimit }"
            >{{ draftLen }}/{{ MAX_PROMPT_CHARS }}</p>
          </div>
          <button
            class="takeover-composer__send"
            type="button"
            :disabled="readonlyMode || busy || sending || !draft.trim() || draftOverLimit"
            @click="onEnterKey"
          >{{ sending ? '发送中…' : '发送' }}</button>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
/* 对外单一样式：仅浅色，不做深色模式适配 */
.takeover-page {
  min-height: 100vh;
  box-sizing: border-box;
  background: #f5f6f8;
  display: flex;
  justify-content: center;
  align-items: flex-start;
  padding: 24px 16px;
}

.takeover-card {
  width: 100%;
  max-width: 860px;
  background: #fff;
  border-radius: 12px;
  box-shadow: 0 2px 12px rgba(15, 23, 42, 0.08);
  overflow: hidden;
  display: flex;
  flex-direction: column;
}

.takeover-card--flat {
  max-width: 480px;
  margin-top: 12vh;
  padding: 32px 24px;
  text-align: center;
}

.takeover-state {
  margin: 0;
  color: #6b7280;
  font-size: 14px;
}

.takeover-error__icon {
  width: 44px;
  height: 44px;
  margin: 0 auto 12px;
  border-radius: 50%;
  background: #fef2f2;
  color: #dc2626;
  font-size: 24px;
  font-weight: 700;
  line-height: 44px;
}

.takeover-error__title {
  margin: 0 0 6px;
  font-size: 16px;
  font-weight: 600;
  color: #1f2937;
}

.takeover-error__hint {
  margin: 0;
  font-size: 13px;
  color: #9ca3af;
}

.takeover-error__draft {
  margin: 10px 0 0;
  font-size: 12px;
  color: #92400e;
}

.takeover-error__retry {
  margin: 14px auto 0;
  display: block;
  padding: 6px 18px;
  border: 1px solid #d1d5db;
  border-radius: 8px;
  background: #fff;
  color: #374151;
  font-size: 13px;
  cursor: pointer;
}

.takeover-error__retry:hover:not(:disabled) {
  background: #f3f4f6;
}

.takeover-error__retry:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}

.takeover-topbar {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: 12px;
  padding: 14px 20px;
  border-bottom: 1px solid #e5e7eb;
}

.takeover-topbar__title {
  margin: 0 0 4px;
  font-size: 16px;
  font-weight: 600;
  color: #111827;
  line-height: 1.4;
}

.takeover-topbar__meta {
  margin: 0;
  font-size: 12px;
  color: #6b7280;
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}

.takeover-topbar__seq {
  color: #9ca3af;
}

.takeover-topbar__side {
  display: flex;
  flex-direction: column;
  align-items: flex-end;
  gap: 6px;
  flex-shrink: 0;
}

.takeover-topbar__badges {
  display: flex;
  align-items: center;
  gap: 8px;
}

.takeover-topbar__expires {
  font-size: 12px;
  color: #9ca3af;
}

.takeover-topbar__expires.is-expiring {
  color: #b45309;
  font-weight: 500;
}

.takeover-topbar__expires.is-expired {
  color: #dc2626;
  font-weight: 600;
}

.takeover-badge {
  display: inline-block;
  padding: 2px 10px;
  border-radius: 999px;
  font-size: 12px;
  font-weight: 500;
  white-space: nowrap;
  background: #f3f4f6;
  color: #6b7280;
}

.takeover-badge--pending { background: #f3f4f6; color: #6b7280; }
.takeover-badge--running { background: #fef3c7; color: #b45309; }
.takeover-badge--paused { background: #dbeafe; color: #1d4ed8; }
.takeover-badge--completed { background: #dcfce7; color: #15803d; }
.takeover-badge--failed { background: #fee2e2; color: #b91c1c; }
.takeover-badge--cancelled { background: #f3f4f6; color: #9ca3af; }
.takeover-badge--needs-review { background: #ede9fe; color: #6d28d9; }
.takeover-badge--unknown { background: #f3f4f6; color: #6b7280; }

.takeover-refresh {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 3px 10px;
  border: none;
  border-radius: 999px;
  background: #f3f4f6;
  color: #6b7280;
  font-size: 12px;
  cursor: pointer;
  white-space: nowrap;
}

.takeover-refresh:hover:not(:disabled) {
  background: #e5e7eb;
  color: #374151;
}

.takeover-refresh:disabled {
  cursor: default;
}

.takeover-refresh__icon {
  width: 10px;
  height: 10px;
  border: 1.5px solid #9ca3af;
  border-top-color: transparent;
  border-radius: 50%;
}

.takeover-refresh.is-busy .takeover-refresh__icon {
  animation: takeover-spin 0.8s linear infinite;
}

@keyframes takeover-spin {
  to { transform: rotate(360deg); }
}

/* 连接中断横幅：消息区上方常驻，自动重试恢复后消失 */
.takeover-disconnect {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 12px;
  padding: 8px 20px;
  background: #fef3c7;
  color: #92400e;
  font-size: 13px;
  border-bottom: 1px solid #fde68a;
}

.takeover-disconnect button {
  padding: 3px 10px;
  border: 1px solid #f59e0b;
  border-radius: 6px;
  background: #fff;
  color: #92400e;
  font-size: 12px;
  cursor: pointer;
  white-space: nowrap;
}

.takeover-messages-wrap {
  position: relative;
  flex: 1;
  min-height: 320px;
  max-height: calc(100vh - 280px);
  display: flex;
}

.takeover-messages {
  flex: 1;
  width: 100%;
  overflow-y: auto;
  padding: 16px 20px;
  background: #fafbfc;
}

.takeover-messages__truncated {
  margin: 0 0 12px;
  padding: 6px 10px;
  background: #f3f4f6;
  border-radius: 6px;
  color: #9ca3af;
  font-size: 12px;
  text-align: center;
}

.takeover-messages__empty {
  margin: 48px 0;
  text-align: center;
  color: #9ca3af;
  font-size: 13px;
}

/* 上翻回看期间浮出的「回到底部」按钮 */
.takeover-jump {
  position: absolute;
  right: 16px;
  bottom: 14px;
  padding: 6px 14px;
  border: none;
  border-radius: 999px;
  background: #1f2937;
  color: #fff;
  font-size: 12px;
  cursor: pointer;
  box-shadow: 0 2px 8px rgba(15, 23, 42, 0.25);
  white-space: nowrap;
}

.takeover-jump:hover {
  background: #111827;
}

.msg {
  display: flex;
  margin-bottom: 14px;
}

.msg--user {
  justify-content: flex-end;
}

.msg__bubble {
  max-width: 76%;
  padding: 10px 14px;
  border-radius: 10px;
  font-size: 14px;
  line-height: 1.6;
  word-break: break-word;
}

.msg--user .msg__bubble {
  background: #2563eb;
  color: #fff;
  border-bottom-right-radius: 2px;
}

.msg--assistant .msg__bubble {
  background: #fff;
  border: 1px solid #e5e7eb;
  border-bottom-left-radius: 2px;
}

/* 乐观发送徽标：贴在 user 气泡左侧 */
.msg__pending {
  align-self: flex-end;
  margin-right: 6px;
  font-size: 11px;
  color: #9ca3af;
  white-space: nowrap;
}

.msg__pending.is-unconfirmed {
  color: #b45309;
}

/* 消息时间戳：气泡外侧 11px 灰字 */
.msg__time {
  align-self: flex-end;
  margin-left: 6px;
  font-size: 11px;
  color: #9ca3af;
  white-space: nowrap;
}

.msg__md {
  font-size: 14px;
}

.msg__md + .msg__md {
  margin-top: 6px;
}

/* 内部过程折叠面板：默认一行计数标记，点开为只读条目列表 */
.msg__internal {
  margin: 4px 0;
}

.msg__internal + .msg__md,
.msg__md + .msg__internal {
  margin-top: 6px;
}

.msg__internal-toggle {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 2px 8px;
  border: none;
  border-radius: 6px;
  background: #f3f4f6;
  color: #9ca3af;
  font-size: 12px;
  cursor: pointer;
}

.msg__internal-toggle:hover {
  background: #e5e7eb;
  color: #6b7280;
}

.msg__internal-chevron {
  width: 0;
  height: 0;
  border-left: 4px solid #9ca3af;
  border-top: 3.5px solid transparent;
  border-bottom: 3.5px solid transparent;
  transition: transform 0.15s;
}

.msg__internal-chevron.is-open {
  transform: rotate(90deg);
}

.msg__internal-body {
  margin-top: 8px;
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.internal-item {
  border: 1px solid #e5e7eb;
  border-radius: 8px;
  background: #f9fafb;
  padding: 8px 10px;
}

.internal-item__head {
  margin: 0;
  display: flex;
  justify-content: space-between;
  gap: 8px;
  align-items: baseline;
}

.internal-item__title {
  font-size: 12px;
  font-weight: 600;
  color: #374151;
  word-break: break-all;
}

.internal-item--reasoning .internal-item__title,
.internal-item--subtask .internal-item__title {
  color: #6b7280;
  font-weight: 500;
}

.internal-item__meta {
  font-size: 11px;
  color: #9ca3af;
  white-space: nowrap;
}

.internal-item__body {
  margin: 6px 0 0;
  padding: 6px 8px;
  background: #f3f4f6;
  border-radius: 6px;
  font-family: ui-monospace, SFMono-Regular, Consolas, monospace;
  font-size: 11px;
  line-height: 1.5;
  color: #4b5563;
  white-space: pre-wrap;
  word-break: break-word;
  max-height: 220px;
  overflow-y: auto;
}

.internal-item--reasoning .internal-item__body {
  font-family: inherit;
  font-size: 12px;
  color: #6b7280;
  font-style: italic;
  background: transparent;
  padding: 4px 0 0;
  max-height: 160px;
}

.takeover-composer {
  border-top: 1px solid #e5e7eb;
  padding: 12px 20px 16px;
  background: #fff;
}

.takeover-composer__warning {
  margin: 0 0 10px;
  padding: 8px 12px;
  border-radius: 8px;
  background: #fef3c7;
  color: #92400e;
  font-size: 13px;
}

/* 只读模式提示条：信息性蓝（区别于冲突/中断的警示黄红） */
.takeover-composer__warning[data-test='readonly-hint'] {
  background: #dbeafe;
  color: #1e40af;
}

.takeover-composer__notice {
  margin: 0 0 10px;
  padding: 8px 12px;
  border-radius: 8px;
  background: #fee2e2;
  color: #b91c1c;
  font-size: 13px;
}

.takeover-composer__busy {
  margin: 0 0 10px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}

.takeover-composer__hint {
  font-size: 13px;
  color: #b45309;
}

.takeover-composer__stop {
  padding: 6px 14px;
  border: 1px solid #ef4444;
  border-radius: 8px;
  background: #fff;
  color: #dc2626;
  font-size: 13px;
  cursor: pointer;
  white-space: nowrap;
}

.takeover-composer__stop:hover:not(:disabled) {
  background: #fef2f2;
}

.takeover-composer__stop.is-armed {
  background: #dc2626;
  border-color: #dc2626;
  color: #fff;
}

.takeover-composer__stop:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}

.takeover-composer__row {
  display: flex;
  gap: 10px;
  align-items: flex-end;
}

.takeover-composer__inputwrap {
  flex: 1;
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.takeover-composer__input {
  width: 100%;
  box-sizing: border-box;
  padding: 10px 12px;
  border: 1px solid #d1d5db;
  border-radius: 8px;
  font-size: 14px;
  line-height: 1.5;
  font-family: inherit;
  resize: none;
  outline: none;
}

.takeover-composer__input:focus {
  border-color: #2563eb;
  box-shadow: 0 0 0 2px rgba(37, 99, 235, 0.15);
}

.takeover-composer__input:disabled {
  background: #f3f4f6;
  color: #9ca3af;
  cursor: not-allowed;
}

.takeover-composer__count {
  margin: 0;
  align-self: flex-end;
  font-size: 11px;
  color: #9ca3af;
}

.takeover-composer__count.is-warn {
  color: #b45309;
}

.takeover-composer__count.is-over {
  color: #dc2626;
  font-weight: 600;
}

.takeover-composer__send {
  padding: 10px 20px;
  border: none;
  border-radius: 8px;
  background: #2563eb;
  color: #fff;
  font-size: 14px;
  cursor: pointer;
  white-space: nowrap;
}

.takeover-composer__send:hover:not(:disabled) {
  background: #1d4ed8;
}

.takeover-composer__send:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}
</style>
