<template>
  <div class="log-viewer" data-test="log-viewer">
    <div class="log-viewer__bar">
      <el-radio-group v-model="activeFile" size="small" @change="switchFile">
        <el-radio-button
          v-for="opt in availableOptions"
          :key="opt.value"
          :data-test="`file-${opt.value}`"
          :value="opt.value"
        >{{ opt.label }}</el-radio-button>
      </el-radio-group>
      <!-- data-test 必须挂在包裹层：ElInput 的 $attrs 会落到内部 <input>，
           [data-test="filter-input"] input 这类后代选择器需要外层宿主。 -->
      <div class="log-viewer__filter" data-test="filter-input">
        <el-input v-model="filter" size="small" clearable
                  placeholder="关键字筛选（等价 grep）" />
      </div>
      <el-button size="small" data-test="pause-btn" @click="togglePause">
        {{ paused ? '继续' : '暂停' }}</el-button>
      <el-switch v-model="autoScroll" size="small" active-text="自动滚动" />
      <el-button size="small" data-test="clear-btn" @click="clearView">清屏</el-button>
      <span class="log-viewer__status">
        <span :class="['log-viewer__dot', `is-${status}`]" />
        {{ statusText }} · 命中 {{ matchedCount }} / 共 {{ lineCount }} 行
      </span>
    </div>
    <div ref="paneRef" class="log-viewer__pane" data-test="log-pane" @scroll="onScroll">
      <div v-if="trimmed" class="log-viewer__marker">— 已裁剪更早日志 —</div>
      <div v-for="(e, i) in visibleEntries" :key="i"
           :class="['log-viewer__line', e.kind === 'marker' ? 'is-marker' : '']">
        {{ e.text }}</div>
      <div v-if="!visibleEntries.length" class="log-viewer__empty">
        {{ status === 'waiting' ? '暂无日志文件（等待产生）' : '（无匹配行）' }}</div>
    </div>
    <el-button v-if="!autoScroll" class="log-viewer__to-bottom" size="small"
               data-test="to-bottom" @click="backToBottom">回到底部</el-button>
  </div>
</template>

<script setup lang="ts">
import { computed, nextTick, onActivated, onDeactivated, onMounted, onUnmounted, ref } from 'vue'
import { ElButton, ElInput, ElRadioButton, ElRadioGroup, ElSwitch } from 'element-plus'
import { ADMIN_LOG_OPTIONS, fetchLogFiles, fetchLogTail, type AdminLogFile } from '@/api/adminLogs'

/**
 * 运行日志跟尾页（2026-10-14 spec §5）：1.5s 增量轮询 + 暂停/自动滚动/筛选。
 * 文件清单来自 ADMIN_LOG_OPTIONS（与后端 LOG_FILES 白名单两侧同步）。
 * 两个常量与轮询契约对齐 spec §4/§5，改动需两侧同步。
 */
const POLL_MS = 1500
const BUFFER_MAX = 5000
const TRIM_BATCH = 1000
const DEFAULT_LIMIT = 300

interface LogEntry { kind: 'line' | 'marker'; text: string }

const activeFile = ref<AdminLogFile>('chat')
/** 实际可切换的日志（拉取 /ai/logs/files 后只保留 exists && size>0）。
 *  后端白名单已移除无写侧的条目；这里再按实际文件过滤，开发直跑（不经 proxy）
 *  时也不会出现永远"等待产生"的 proxy-* 页签。初始只渲染 chat（必然有写侧），
 *  避免首次刷新前闪现不存在的页签。 */
const availableOptions = ref<{ value: AdminLogFile; label: string }[]>([
  { value: 'chat', label: 'ai-chat.log' },
])
const entries = ref<LogEntry[]>([])
const offsetRef = ref(-1)
const paused = ref(false)
const autoScroll = ref(true)
const filter = ref('')
const status = ref<'ok' | 'error' | 'waiting'>('ok')
const trimmed = ref(false)
const paneRef = ref<HTMLElement | null>(null)
let timer: ReturnType<typeof setInterval> | null = null
// 路由组件是否处于激活态（非响应式：没有模板依赖它）。内容被 keep-alive
// 缓存时组件仍“存活”，只有 activated/deactivated 能反映用户是否在看它。
let active = true

const lineEntries = computed(() => entries.value.filter(e => e.kind === 'line'))
const lineCount = computed(() => lineEntries.value.length)
const matchedCount = computed(() => {
  const kw = filter.value.trim().toLowerCase()
  if (!kw) return lineCount.value
  return lineEntries.value.filter(e => e.text.toLowerCase().includes(kw)).length
})
const visibleEntries = computed(() => {
  const kw = filter.value.trim().toLowerCase()
  return entries.value.filter(e =>
    e.kind === 'marker' || !kw || e.text.toLowerCase().includes(kw))
})
const statusText = computed(() =>
  status.value === 'ok' ? '实时' : status.value === 'waiting' ? '等待文件' : '连接中断')

function scrollToBottom() {
  void nextTick(() => {
    const el = paneRef.value
    if (el) el.scrollTop = el.scrollHeight
  })
}

function appendLines(lines: string[]) {
  if (!lines.length) return
  for (const text of lines) entries.value.push({ kind: 'line', text })
  if (entries.value.length > BUFFER_MAX) {
    entries.value.splice(0, TRIM_BATCH)
    trimmed.value = true
  }
  if (autoScroll.value) scrollToBottom()
}

let epoch = 0   // 在途响应作废序号：新轮询/切文件自增，旧响应落地时丢弃

async function poll() {
  if (document.hidden || paused.value) return
  const my = ++epoch
  try {
    const r = await fetchLogTail(activeFile.value, offsetRef.value, DEFAULT_LIMIT)
    if (my !== epoch) return   // 响应在途期间已被更新轮询/切文件作废
    if (r.missing) {
      status.value = 'waiting'
      return
    }
    status.value = 'ok'
    if (r.rotated && offsetRef.value >= 0) {
      // 轮转/截断：清缓冲、留分隔线，再把新文件的尾窗行补进来
      entries.value = [{
        kind: 'marker',
        text: `— 文件已轮转，重新加载（${new Date().toLocaleTimeString()}） —`,
      }]
      trimmed.value = false
    }
    offsetRef.value = r.offset
    appendLines(r.lines)
  } catch {
    if (my === epoch) status.value = 'error'
  }
}

function stopTimer() {
  if (timer) { clearInterval(timer); timer = null }
}
function startTimer() {
  if (!timer) timer = setInterval(() => { void poll() }, POLL_MS)
}

// ---- 可用日志清单（10s 刷新一次；只渲染有内容的文件，消灭空页签） ----
const FILES_REFRESH_MS = 10_000
let filesTimer: ReturnType<typeof setInterval> | null = null

async function refreshFiles() {
  if (document.hidden) return
  try {
    const r = await fetchLogFiles()
    const usable = (r.files || [])
      .filter(f => f.exists && f.size > 0)
      .map(f => ({ value: f.name, label: f.label }))
    // 一个可用文件都没有（日志路径被 AI_CHAT_LOG_FILE 覆写/首次部署）：
    // 保留 chat 页显示"等待产生"，而不是给一排空页签
    availableOptions.value = usable.length
      ? usable
      : ADMIN_LOG_OPTIONS.filter(o => o.value === 'chat')
    if (!availableOptions.value.some(o => o.value === activeFile.value)) {
      activeFile.value = availableOptions.value[0].value
      switchFile()
    }
  } catch { /* 静默：保持上次清单，轮询继续重试 */ }
}
function startFilesTimer() {
  if (!filesTimer) filesTimer = setInterval(() => { void refreshFiles() }, FILES_REFRESH_MS)
}
function stopFilesTimer() {
  if (filesTimer) { clearInterval(filesTimer); filesTimer = null }
}

function togglePause() {
  paused.value = !paused.value
  if (paused.value) stopTimer()
  else { startTimer(); void poll() }
}

function switchFile() {
  stopTimer()
  epoch++               // 作废在途响应：暂停中切换时旧文件的行不得落入新缓冲
  offsetRef.value = -1
  entries.value = []
  trimmed.value = false
  status.value = 'ok'
  if (!paused.value) { startTimer(); void poll() }
}

function clearView() {
  entries.value = []
  trimmed.value = false
}

function backToBottom() {
  autoScroll.value = true
  scrollToBottom()
}

function onScroll() {
  const el = paneRef.value
  if (!el) return
  const nearBottom = el.scrollTop + el.clientHeight >= el.scrollHeight - 24
  autoScroll.value = nearBottom
}

function onVisibility() {
  if (document.hidden) { stopTimer(); stopFilesTimer() }
  // keep-alive 下导航离开后，切走/切回浏览器 tab 也会触发 visibilitychange；
  // 不校验 active 会在无人查看的缓存页面上复活 1.5s 轮询。
  else if (active && !paused.value) {
    startTimer(); void poll(); startFilesTimer(); void refreshFiles()
  }
}

onMounted(() => {
  active = true
  document.addEventListener('visibilitychange', onVisibility)
  startTimer()
  void poll()
  startFilesTimer()
  void refreshFiles()
})
onUnmounted(() => {
  document.removeEventListener('visibilitychange', onVisibility)
  stopTimer()
  stopFilesTimer()
})
// ContentArea 用 <keep-alive> 缓存路由组件，导航离开走 deactivated 而非 unmounted，
// 轮询必须在这条路径上停/续，否则后台会持续每 1.5s 打一次 /ai/logs/tail。
// `!timer` 守卫：首次挂载时 activated 与 mounted 同批触发，mounted 已 startTimer，
// 无守卫会以 offset=-1 再发一次重复请求（同一尾窗被 append 两遍 → 行重复）。
onDeactivated(() => {
  active = false
  stopTimer()
  stopFilesTimer()
})
onActivated(() => {
  active = true
  if (!paused.value && !timer) { startTimer(); void poll() }
  startFilesTimer()
  void refreshFiles()
})
</script>

<style scoped lang="scss">
.log-viewer {
  position: relative;
  display: flex;
  flex-direction: column;
  height: 100%;
  min-height: 400px;
}
.log-viewer__bar {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  margin-bottom: 8px;
}
.log-viewer__filter { width: 220px; }
.log-viewer__status {
  margin-left: auto;
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 12px;
  color: var(--el-text-color-secondary);
}
.log-viewer__dot {
  width: 8px; height: 8px; border-radius: 50%; background: #67c23a;
  &.is-error { background: #f56c6c; }
  &.is-waiting { background: #e6a23c; }
}
.log-viewer__pane {
  flex: 1;
  min-height: 0;
  overflow: auto;
  background: #1e1e1e;
  color: #d4d4d4;
  font-family: Consolas, 'Courier New', monospace;
  font-size: 12px;
  line-height: 1.5;
  padding: 8px 10px;
  border-radius: 4px;
  white-space: pre-wrap;
  word-break: break-all;
}
.log-viewer__line.is-marker,
.log-viewer__marker {
  color: #e6a23c;
  text-align: center;
  margin: 4px 0;
}
.log-viewer__empty {
  color: #666;
  text-align: center;
  padding-top: 40px;
}
.log-viewer__to-bottom {
  position: absolute;
  right: 24px;
  bottom: 24px;
}
</style>
