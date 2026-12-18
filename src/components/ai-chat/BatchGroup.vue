<template>
  <div class="batch-group">
    <div class="batch-group__head" :class="{ open: expanded }" @click="toggle">
      <ElIcon class="caret"><ArrowRight v-if="!expanded" /><ArrowDown v-else /></ElIcon>
      <div class="bg-main">
        <span class="bg-name" :title="batch.name">{{ batch.name }}</span>
        <div class="bg-sub">
          <span :class="`badge badge--${batch.status}`">{{ statusLabel(batch.status) }}</span>
          <span class="bg-meta">{{ batch.done }}/{{ batch.total }}</span>
          <span class="bg-am" :title="modelsTitle">{{ agentModelLabel }}</span>
          <ElIcon class="bg-id-copy" title="复制批任务 ID"
                  @click.stop="copyId(batch.id, '批任务')"><DocumentCopy /></ElIcon>
          <span class="bg-actions" @click.stop>
            <ElIcon title="搜索本批任务" @click="emit('searchInBatch')"><Search /></ElIcon>
            <ElIcon title="编辑 Agent/模型" @click="editOpen = true"><Setting /></ElIcon>
            <ElIcon title="追加文件" @click="appendOpen = true"><Plus /></ElIcon>
            <ElIcon v-if="['pending', 'running'].includes(batch.status)" title="暂停全部（可继续）"
                    @click="onPause"><VideoPause /></ElIcon>
            <ElIcon v-if="['pending', 'running', 'paused'].includes(batch.status)" title="中断全部（标记取消，之后可继续）"
                    @click="onStop"><CircleClose /></ElIcon>
            <ElIcon v-if="batch.cancelled || batch.paused" title="继续运行（从暂停/中断处继续）"
                    @click="onResume"><VideoPlay /></ElIcon>
            <ElIcon v-if="batch.failed" title="重试失败" @click="onRetry"><RefreshRight /></ElIcon>
            <ElIcon title="删除批次" @click="onDelete"><Delete /></ElIcon>
          </span>
        </div>
      </div>
    </div>
    <div v-if="expanded" class="batch-group__body">
      <div v-for="s in visibleSessions" :key="s.id"
           class="bg-child" :class="{ active: s.id === activeSessionId }"
           @click="$emit('selectChild', s.id)">
        <span :class="`dot dot--${s.status}`" />
        <span class="bg-child__file">{{ fileName(s.batch_input_file) }}</span>
        <span class="bg-child__preview"
              :class="{ 'is-error': s.status === 'failed' && !!s.error_message }"
              :title="(['failed', 'cancelled'].includes(s.status) && s.error_message) || s.last_message_preview || ''">
          {{ (['failed', 'cancelled'].includes(s.status) && s.error_message) ? s.error_message : (s.last_message_preview || '') }}
        </span>
        <span v-if="(s.gate_failed ?? 0) > 0" class="gate-badge gate-badge--fail"
              title="动作门禁未通过:缺失项见子任务 error_message">门禁 ×{{ s.gate_failed }}</span>
        <span v-else-if="(s.gate_passed ?? 0) > 0" class="gate-badge gate-badge--pass"
              title="动作门禁核对全部通过">门禁 ✓</span>
        <span v-if="s.model" class="bg-child__model" :title="`本子任务执行模型: ${s.model}`">
          {{ shortModel(s.model) }}</span>
        <ElIcon v-if="['pending', 'running'].includes(s.status)"
                class="bg-child__cancel" title="中断此任务"
                @click.stop="onCancel(s.id)"><VideoPause /></ElIcon>
        <ElIcon v-if="s.status === 'paused'"
                class="bg-child__resume" title="继续此任务（从中断处续跑，不影响其他任务）"
                @click.stop="onResumeChild(s.id)"><VideoPlay /></ElIcon>
        <ElIcon class="bg-child__copy" title="复制子任务 ID"
                @click.stop="copyId(s.id, '子任务')"><DocumentCopy /></ElIcon>
        <ElIcon v-if="['completed', 'failed', 'cancelled'].includes(s.status)"
                class="bg-child__reexec" title="重新执行（清空上下文）"
                @click.stop="onReexec(s.id)"><RefreshLeft /></ElIcon>
      </div>
      <div v-if="!store.activeSessions.length" class="bg-empty">加载中…</div>
      <button
        v-if="hiddenChildCount > 0"
        class="bg-children-more" type="button"
        data-test="batch-children-more"
        @click.stop="childLimit += CHILD_PAGE_SIZE"
      >
        显示更多（还有 {{ hiddenChildCount }} 个）
      </button>
    </div>
    <AppendFilesDialog v-model="appendOpen" :batch-id="batch.id" @appended="onAppended" />
    <EditBatchConfigDialog v-model="editOpen" :batch="batch" @saved="onConfigSaved" />
  </div>
</template>
<script setup lang="ts">
import { ref, computed, watch } from 'vue'
import { ElIcon, ElMessageBox, ElMessage } from 'element-plus'
import { ArrowRight, ArrowDown, Plus, RefreshRight, RefreshLeft, Delete, Setting, VideoPause, VideoPlay, CircleClose, Search, DocumentCopy } from '@element-plus/icons-vue'
import { useAiChatBatchesStore } from '@/stores/aiChatBatches'
import { cancelChild } from '@/api/aiChatBatches'
import AppendFilesDialog from './AppendFilesDialog.vue'
import EditBatchConfigDialog from './EditBatchConfigDialog.vue'
import type { AiChatBatch } from '@/types/aiChatBatch'

const props = defineProps<{ batch: AiChatBatch; activeSessionId: string | null }>()

/** 批任务/子任务 ID 复制(Open API 调用、工单排查都需要);剪贴板不可用时兜底展示 */
async function copyId(id: string, kind: string) {
  try {
    await navigator.clipboard.writeText(id)
    ElMessage.success(`${kind} ID 已复制：${id}`)
  } catch {
    ElMessage({ message: `${kind} ID：${id}`, type: 'info', duration: 10000, showClose: true })
  }
}
const emit = defineEmits<{ (e: 'selectChild', id: string): void; (e: 'searchInBatch'): void }>()
const store = useAiChatBatchesStore()
const appendOpen = ref(false)
const editOpen = ref(false)
const expanded = computed(() => store.activeBatch?.id === props.batch.id)

// 子任务会话按 batch_seq 降序展示：最新创建/追加的排最上面（旧会话沉底）。
const sortedSessions = computed(() =>
  [...store.activeSessions].sort((a, b) => (b.batch_seq ?? 0) - (a.batch_seq ?? 0)))
// 大批次只渲染前 CHILD_PAGE_SIZE 行（每行带操作图标/悬浮态，数百行会拖死主线程）；
// 「显示更多」按页放大窗口。当前打开的子任务必须始终留在窗口内。
const CHILD_PAGE_SIZE = 50
const childLimit = ref(CHILD_PAGE_SIZE)
const visibleSessions = computed(() => sortedSessions.value.slice(0, childLimit.value))
const hiddenChildCount = computed(() =>
  Math.max(0, sortedSessions.value.length - visibleSessions.value.length))
watch(
  [() => props.activeSessionId, () => sortedSessions.value],
  ([sid, rows]) => {
    if (!sid) return
    const idx = rows.findIndex(s => s.id === sid)
    if (idx >= childLimit.value) childLimit.value = idx + 1
  },
  { immediate: true },
)

// 多模型批（2026-10-27）展示：批行 model 只存首模型（兼容旧读者），组头
// 若照搬会让人误以为整批只有一个模型——列表非空时标注模型数，悬浮给全量；
// 子任务行各自展示轮询分配到的 model（单模型批子会话为 NULL，不显示）
const batchModels = computed(() =>
  Array.isArray((props.batch as any).models) ? ((props.batch as any).models as string[]) : [])
const agentModelLabel = computed(() => {
  const agent = props.batch.agent || '默认'
  const model = batchModels.value.length > 1
    ? `${batchModels.value[0].split('/').pop()} 等 ${batchModels.value.length} 个模型`
    : (props.batch.model || '默认')
  return `${agent} · ${model}`
})
const modelsTitle = computed(() => batchModels.value.length > 1
  ? `多模型轮询分配：\n${batchModels.value.map((m, i) => `子任务 ${i} 起 → ${m}（按序轮流）`).join('\n')}`
  : '')
function shortModel(m: string) { return m.split('/').pop() || m }

function toggle() {
  if (expanded.value) store.clearSelection()
  else store.selectBatch(props.batch.id)
}
function statusLabel(s: string) {
  return ({ pending: '待运行', running: '运行中', paused: '已暂停', completed: '已完成', partial: '部分失败', failed: '失败', cancelled: '已取消' } as Record<string, string>)[s] || s
}
function fileName(p?: string | null) { return (p || '').split('/').pop() || '' }
async function onRetry() { try { await store.retryFailed(props.batch.id) } catch { ElMessage.error('重试失败') } }
async function onStop() {
  try {
    await ElMessageBox.confirm(
      '中断全部子任务？排队中的不再执行，运行中的将被中断，已暂停的将转为取消。中断后可点「继续运行」在原工作上恢复。',
      '中断批任务', { type: 'warning' },
    )
    await store.stopBatch(props.batch.id)
    ElMessage.success('已请求中断')
    if (expanded.value) await store.selectBatch(props.batch.id)
  } catch (e: unknown) {
    if (e === 'cancel') return
    const err = e as { response?: { data?: { error?: string } } }
    ElMessage.error(err.response?.data?.error || '中断失败')
  }
}
async function onPause() {
  try {
    await ElMessageBox.confirm(
      '暂停全部子任务？运行中的回合会被中断并记为「已暂停」（不算失败），之后可点「继续运行」从原工作续跑。',
      '暂停批任务', { type: 'warning' },
    )
    await store.pauseBatch(props.batch.id)
    ElMessage.success('已请求暂停')
    if (expanded.value) await store.selectBatch(props.batch.id)
  } catch (e: unknown) {
    if (e === 'cancel') return
    const err = e as { response?: { data?: { error?: string } } }
    ElMessage.error(err.response?.data?.error || '暂停失败')
  }
}
async function onResume() {
  try {
    await store.resumeBatch(props.batch.id)
    ElMessage.success('已继续运行')
    if (!expanded.value) await store.selectBatch(props.batch.id)
  } catch (e: unknown) {
    const err = e as { response?: { data?: { error?: string } } }
    ElMessage.error(err.response?.data?.error || '继续运行失败')
  }
}
async function onDelete() {
  // P0 §10.4：运行中/待运行/暂停的批次不能直接删除——先停止再删除。
  const nonTerminal = ['pending', 'running', 'paused'].includes(props.batch.status)
  try {
    if (nonTerminal) {
      await ElMessageBox.confirm(
        '运行中的批任务不能直接删除。是否先停止任务并删除？运行中的子任务将被中断。',
        '停止并删除', { type: 'warning', confirmButtonText: '停止并删除' },
      )
      await store.removeBatch(props.batch.id, { stop: true })
    } else {
      await ElMessageBox.confirm('删除该批次及其所有子任务？', '删除', { type: 'warning' })
      await store.removeBatch(props.batch.id)
    }
    ElMessage.success('已删除')
  } catch (e: unknown) {
    if (e === 'cancel') return
    const err = e as { response?: { data?: { error?: { message?: string } | string } } }
    const raw = err?.response?.data?.error
    const msg = (typeof raw === 'string' ? raw : raw?.message) || '删除失败'
    ElMessage.error(msg)
  }
}
async function onReexec(sessionId: string) {
  try { await store.reexecuteChild(props.batch.id, sessionId) }
  catch (e: unknown) {
    const err = e as { response?: { data?: { error?: string } } }
    ElMessage.error(err.response?.data?.error || '重新执行失败')
  }
}
async function onResumeChild(sessionId: string) {
  try {
    await ElMessageBox.confirm(
      '继续此任务？将从中断处续跑（保留已有上下文），不影响其他已暂停的任务。',
      '继续任务', { type: 'info', confirmButtonText: '继续' },
    )
  } catch { return }
  try {
    await store.resumeChild(props.batch.id, sessionId)
    ElMessage.success('已继续运行')
  } catch (e: unknown) {
    const err = e as { response?: { data?: { error?: string } } }
    ElMessage.error(err.response?.data?.error || '继续失败')
  }
}
async function onCancel(sessionId: string) {
  try {
    await ElMessageBox.confirm(
      '确定中断此任务？中断后可在批次上点「继续运行」从中断处恢复。',
      '中断任务', { type: 'warning' },
    )
    await cancelChild(props.batch.id, sessionId)
    ElMessage.success('已请求中断')
    if (expanded.value) await store.selectBatch(props.batch.id)
  } catch (e: unknown) {
    if (e === 'cancel') return
    const err = e as { response?: { data?: { error?: string } } }
    ElMessage.error(err.response?.data?.error || '中断失败')
  }
}
async function onAppended() { if (expanded.value) await store.selectBatch(props.batch.id) }
async function onConfigSaved() { if (expanded.value) await store.selectBatch(props.batch.id) }
</script>
<style scoped>
.batch-group__head { display: flex; align-items: flex-start; gap: 4px; padding: 6px 8px;
  cursor: pointer; border-radius: 6px; font-size: 13px; }
.batch-group__head:hover { background: var(--el-fill-color-light); }
.batch-group__head .caret { flex: 0 0 auto; margin-top: 3px; }
/* 标题区独占一行自由折行（任务名完整可读），元信息收进标题下方一条紧凑行 */
.bg-main { flex: 1; min-width: 0; }
/* 显式主文本色：无 color 会继承 body 的浅色模式编译色 #303133，深色模式下不可读 */
.bg-name { display: block; font-weight: 600; overflow-wrap: anywhere; line-height: 1.35; color: var(--el-text-color-primary); }
.bg-sub { display: flex; align-items: center; gap: 6px; margin-top: 3px; min-width: 0; }
.bg-meta, .bg-am { color: var(--el-text-color-secondary); font-size: 11px; }
.bg-am { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.bg-id-copy { flex: 0 0 auto; color: var(--el-text-color-secondary); cursor: pointer; }
.bg-actions { display: flex; gap: 6px; margin-left: auto; flex: 0 0 auto; }
.bg-actions .el-icon { cursor: pointer; }
.batch-group__body { padding-left: 18px; }
.bg-child { display: flex; align-items: center; gap: 6px; padding: 5px 8px; cursor: pointer;
  border-radius: 6px; font-size: 12px; }
.bg-child:hover, .bg-child.active { background: var(--el-fill-color); }
.bg-child__file { flex: 0 0 auto; max-width: 40%; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: var(--el-text-color-primary); }
.bg-child__preview { color: var(--el-text-color-secondary); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.bg-child__preview.is-error { color: var(--el-color-danger); }
.dot { width: 8px; height: 8px; border-radius: 50%; background: var(--el-color-info); flex: 0 0 auto; }
.dot--completed { background: var(--el-color-success); }
.dot--failed { background: var(--el-color-danger); }
.dot--running { background: var(--el-color-warning); }
.dot--paused { background: var(--el-color-primary-light-3); }
.dot--cancelled { background: var(--el-text-color-secondary); }
.bg-child__cancel { cursor: pointer; flex: 0 0 auto; color: var(--el-text-color-secondary); }
.bg-child__cancel:hover { color: var(--el-color-danger); }
.bg-child__resume { cursor: pointer; flex: 0 0 auto; color: var(--el-text-color-secondary); }
.bg-child__resume:hover { color: var(--el-color-success); }
.bg-child__copy, .bg-id-copy { cursor: pointer; flex: 0 0 auto; color: var(--el-text-color-secondary); }
.bg-child__copy:hover, .bg-id-copy:hover { color: var(--el-color-primary); }
.bg-child__reexec { cursor: pointer; flex: 0 0 auto; color: var(--el-text-color-secondary); }
.bg-child__reexec:hover { color: var(--el-color-primary); }
.bg-empty { padding: 6px 8px; color: var(--el-text-color-secondary); font-size: 12px; }
.bg-children-more {
  display: block; width: 100%; margin: 2px 0 4px; padding: 5px 8px;
  border: none; border-radius: 6px; background: none; cursor: pointer;
  text-align: left; font-size: 12px; color: var(--el-color-primary);
}
.bg-children-more:hover { background: var(--el-fill-color-light); }
.badge { font-size: 10px; padding: 1px 6px; border-radius: 8px; background: var(--el-fill-color);
  color: var(--el-text-color-secondary); flex: 0 0 auto; }
.badge--running { background: var(--el-color-warning-light-8); color: var(--el-color-warning); }
.badge--paused { background: var(--el-color-primary-light-8); color: var(--el-color-primary); }
.badge--completed { background: var(--el-color-success-light-8); color: var(--el-color-success); }
.badge--failed { background: var(--el-color-danger-light-8); color: var(--el-color-danger); }
.badge--partial { background: var(--el-color-warning-light-8); color: var(--el-color-warning); }
.badge--pending { background: var(--el-fill-color); color: var(--el-text-color-secondary); }
.gate-badge { flex: 0 0 auto; font-size: 10px; padding: 1px 6px; border-radius: 8px; }
.gate-badge--fail { background: var(--el-color-danger-light-8); color: var(--el-color-danger); }
.gate-badge--pass { background: var(--el-color-success-light-8); color: var(--el-color-success); }
.bg-child__model {
  flex: 0 0 auto; font-size: 10px; max-width: 140px; overflow: hidden;
  text-overflow: ellipsis; white-space: nowrap; padding: 1px 6px; border-radius: 8px;
  background: var(--el-fill-color-light); color: var(--el-text-color-secondary);
}
</style>
