<template>
  <ElDialog
    :model-value="modelValue"
    @update:model-value="$emit('update:modelValue', $event)"
    title="新建批任务" width="760px"
  >
    <div class="batch-create">
      <div class="row">
        <label>批任务名</label>
        <ElInput v-model="name" data-test="name" placeholder="给这批任务起个名" />
      </div>

      <div class="row">
        <label>模板</label>
        <div class="row__inline">
          <ElSelect v-model="selectedTemplateId"
                    placeholder="可选: 从已保存模板填充（可输入关键词筛选）"
                    clearable filterable
                    @change="onPickTemplate"
                    @visible-change="(v: boolean) => v && loadTemplates()">
            <ElOption v-for="t in sortedTemplates" :key="t.id" :label="t.name" :value="t.id">
              <span>{{ t.name }}</span>
              <span v-if="lastUsedAt(t.id)" class="tpl-recent">最近使用</span>
            </ElOption>
          </ElSelect>
          <ElButton link @click="handleManageTemplates">管理模板</ElButton>
        </div>
        <!-- P2 §6.3：应用前可预览模板内容；填入 Prompt 后仍可编辑 -->
        <div v-if="selectedTemplate" class="tpl-preview" data-test="tpl-preview">{{ selectedTemplate.content }}</div>
      </div>

      <div class="row">
        <label>Prompt</label>
        <ElInput v-model="prompt" type="textarea" :rows="6"
                 data-test="prompt"
                 placeholder="例如: 根据上传的指导书开发巡检用例…" />
      </div>

      <div class="row">
        <label>Agent <span style="color:var(--el-text-color-placeholder);font-size:11px">（可选，可手填项目 Agent 名）</span></label>
        <ElSelect v-model="selectedAgent" placeholder="使用 OpenCode 默认 Agent"
                  clearable filterable allow-create default-first-option>
          <ElOption v-for="a in agents" :key="a.name" :label="a.name" :value="a.name">
            <span>{{ a.name }}</span>
            <span v-if="a.description" style="color:#909399;font-size:11px;margin-left:6px">{{ a.description }}</span>
          </ElOption>
        </ElSelect>
      </div>

      <div class="row">
        <label>模型 <span style="color:var(--el-text-color-placeholder);font-size:11px">（可选 · 可多选：多选时子任务按顺序轮询分配模型，适合同题对比；留空=默认）</span></label>
        <ElSelect v-model="selectedModels" multiple placeholder="使用默认模型" clearable filterable
                  data-test="model-select">
          <ElOption v-for="m in models" :key="m.id" :label="m.label" :value="m.id" />
        </ElSelect>
      </div>

      <div class="row">
        <label>预置仓库 <span style="color:var(--el-text-color-placeholder);font-size:11px">（可选 · Agent/Skill）</span></label>
        <ElInput v-model="provisionRepo" placeholder="git URL，克隆进每个子会话的 .opencode/（仓库根 = .opencode 内容）" />
        <ElInput v-model="provisionRef" placeholder="分支 / tag / commit（可选）" style="margin-top:6px" />
        <div style="color:var(--el-text-color-placeholder);font-size:11px;margin-top:4px">
          会话启动前克隆，使项目级 Agent/Skill 可用；克隆失败会降级用全局 Agent 并在会话内提示。
        </div>
      </div>

      <div class="row">
        <label>动作门禁 <span style="color:var(--el-text-color-placeholder);font-size:11px">（可选 · 子任务结束时逐条核对账本：脚本执行过没有、仓库克隆了没有、知识文件读了没有）</span></label>
        <div class="row__inline">
          <ElCheckbox v-model="gateEnabled" data-test="gate-enabled">启用动作门禁</ElCheckbox>
          <ElCheckbox v-model="gateRetry" data-test="gate-retry"
                      :disabled="!gateEnabled">门禁不过时自动修正（原会话继续执行，补齐缺失动作后重新核对）</ElCheckbox>
          <ElSelect v-model="gatePolicyId" data-test="gate-policy-select"
                    clearable placeholder="引用门禁策略（可选）"
                    :disabled="!gateEnabled" style="width: 260px">
            <ElOption v-for="p in policies" :key="p.id" :value="p.id"
                      :label="`${p.name}（${p.checks.length} 条规则）`" />
          </ElSelect>
        </div>
        <div class="row__inline">
          <ElButton link data-test="gate-extract" :loading="extracting"
                    :disabled="!prompt.trim()"
                    @click="onExtract">AI 提炼（按 Prompt 与 Skill 步骤生成建议）</ElButton>
        </div>
        <template v-if="gateEnabled">
          <!-- 规则行编辑(2026-10-11 spec §8.4):与批编辑对话框/管理页门禁策略
               共用 GateCheckRows(同一套字段与提交归一,见该组件 serializeChecks) -->
          <GateCheckRows v-model="gateChecks">
            <template #footer>
              <span style="color:var(--el-text-color-placeholder);font-size:11px">
                核对不过门的子任务将标记失败并写明缺失项;指定子代理时只核对它们的动作,留空则对所有子代理生效。
              </span>
            </template>
          </GateCheckRows>
        </template>
      </div>

      <div class="row">
        <label>优先级 <span style="color:var(--el-text-color-placeholder);font-size:11px">（可选 · 0-100，数字越大越优先；同优先级按创建时间先后排队；默认 0）</span></label>
        <ElInputNumber v-model="priority" :min="0" :max="100" :step="1"
                       data-test="priority" style="width: 180px" />
      </div>

      <div class="row">
        <label>并发上限 <span style="color:var(--el-text-color-placeholder);font-size:11px">（可选 · 本批同时执行的子任务数，留空=跟随全局并发；保存后可在编辑对话框调整，立即生效）</span></label>
        <ElInputNumber v-model="maxConcurrency" :min="1" :max="100" :step="1"
                       :value-on-clear="null" placeholder="留空=跟随全局并发"
                       data-test="max-concurrency" style="width: 220px" />
      </div>

      <div class="row">
        <label>完成 Webhook <span style="color:var(--el-text-color-placeholder);font-size:11px">（可选 · 批任务进入终态 completed/partial/failed 时主动 POST 通知该 URL；可配置 HMAC-SHA256 签名密钥）</span></label>
        <ElInput v-model="callbackUrl" data-test="callback-url" clearable
                 placeholder="https://example.com/webhook（留空=不回调）" />
        <ElInput v-model="callbackSecret" data-test="callback-secret"
                 type="password" show-password autocomplete="new-password"
                 placeholder="签名密钥（可选 · 留空则回调不携带签名）" style="margin-top:6px" />
        <div style="color:var(--el-text-color-placeholder);font-size:11px;margin-top:4px">
          请求头 X-Webhook-Event: ai_batch_completed、X-Webhook-Timestamp、X-Webhook-Signature；
          签名密钥只写不读，创建后不会再回显。
        </div>
      </div>

      <div class="row">
        <label>子代理会话复用 <span style="color:var(--el-text-color-placeholder);font-size:11px">（可选 · 勾选的子代理在本任务内跨轮次续跑同一会话，保留历史上下文；气泡展开可分段查看）</span></label>
        <ElSelect v-model="reuseAgents" multiple filterable clearable data-test="reuse-select"
                  placeholder="选择需要复用会话的子代理（留空=不启用）" style="width:100%">
          <ElOption v-for="a in subagentOptions" :key="a.name" :label="a.name" :value="a.name">
            <span>{{ a.name }}</span>
            <span v-if="a.description" style="color:#909399;font-size:11px;margin-left:6px">{{ a.description }}</span>
          </ElOption>
        </ElSelect>
      </div>

      <div class="row row--inline">
        <ElCheckbox v-model="saveAsTemplate">保存为新模板</ElCheckbox>
        <ElInput v-if="saveAsTemplate"
                 v-model="templateName" placeholder="模板名" style="max-width: 240px;" />
      </div>

      <div class="row">
        <label>文件 ({{ stagedFiles.length }} / 50)</label>
        <ElUpload
          :auto-upload="false" multiple :show-file-list="false"
          @change="onPick" class="upload">
          <ElButton>+ 选择文件...</ElButton>
        </ElUpload>
        <ul class="files">
          <li v-for="f in stagedFiles" :key="f.path">
            <span>{{ f.name }}</span>
            <ElButton link size="small" @click="removeFile(f)">移除</ElButton>
          </li>
          <li v-for="f in uploading" :key="`u-${f.id}`" class="files__uploading">
            <span>{{ f.name }} ({{ f.progress }}%)</span>
          </li>
          <li v-for="f in failed" :key="`f-${f.id}`" class="files__failed">
            <span>{{ f.name }} — {{ f.error }}</span>
            <ElButton link size="small" @click="removeFailed(f)">移除</ElButton>
          </li>
        </ul>
      </div>
    </div>

    <template #footer>
      <ElButton @click="$emit('update:modelValue', false)">取消</ElButton>
      <ElButton type="primary" data-test="create-btn"
                :disabled="!canCreate" :loading="submitting"
                @click="submit">创建</ElButton>
    </template>
  </ElDialog>
</template>

<script setup lang="ts">
import { ref, computed, onMounted, watch } from 'vue'
import {
  ElDialog, ElInput, ElInputNumber, ElSelect, ElOption, ElCheckbox, ElButton, ElUpload,
  ElMessage,
} from 'element-plus'
import { stagingUpload, createBatch, listBatches, extractActionChecks } from '@/api/aiChatBatches'
import { listTemplates, createTemplate } from '@/api/aiChatPromptTemplates'
import { listGatePolicies } from '@/api/gatePolicies'
import type { GatePolicy } from '@/api/gatePolicies'
import GateCheckRows from '@/components/admin/GateCheckRows.vue'
import type { GateCheckEditRow } from '@/components/admin/GateCheckRows.vue'
import { serializeChecks } from '@/components/admin/GateCheckRows.vue'
import { listAgents, listModels } from '@/api/aiChat'
import type { AgentInfo, ModelInfo } from '@/api/aiChat'
import type { AiChatBatchDetail, AiChatPromptTemplate, StagedFile } from '@/types/aiChatBatch'
import { lastUsedAt, recordTemplateUse } from '@/utils/templatePrefs'

const props = defineProps<{ modelValue: boolean }>()
const emit = defineEmits<{
  (e: 'update:modelValue', v: boolean): void
  (e: 'created', detail: AiChatBatchDetail): void
  (e: 'manageTemplates'): void
}>()

const name = ref('')
const prompt = ref('')
const selectedTemplateId = ref<string | null>(null)
const templates = ref<AiChatPromptTemplate[]>([])
const stagedFiles = ref<StagedFile[]>([])
const saveAsTemplate = ref(false)
const templateName = ref('')
const submitting = ref(false)
const selectedAgent = ref<string>('')
const agents = ref<AgentInfo[]>([])
// 多模型（2026-10-27）：多选时子会话按顺序轮询分配，派发子会话快照优先
const selectedModels = ref<string[]>([])
const models = ref<ModelInfo[]>([])
const provisionRepo = ref<string>('')
// 动作门禁(设计 §5.2 入口 A):开启后随创建请求下发 action_checks,
// 子任务终态由服务端按账本核对。scope 固定 tree(覆盖子代理),界面不暴露。
const gateEnabled = ref(false)
// 修正开关(设计 §5.4):门禁不过时原会话 continue 修正(默认关)
const gateRetry = ref(false)
// 门禁行类型与提交归一见共享组件 GateCheckRows(行编辑 + serializeChecks);
// raw=回填留存的原始行(仅 pre 透传分支读,post/checkpoint 白名单重建不读它)
const gateChecks = ref<GateCheckEditRow[]>([])
// 引用门禁策略(2026-10-11 spec §8.2):命名的规则集,批引用即生效;
// 下拉拉取失败静默(空下拉不阻塞表单)
const policies = ref<GatePolicy[]>([])
const gatePolicyId = ref<string>('')
async function loadPolicies() {
  try { policies.value = (await listGatePolicies()).policies } catch { /* non-fatal */ }
}
const extracting = ref(false)
// 子代理会话复用（2026-09-24）：勾选的 agent 在本任务内由系统强制续跑同一
// 子会话（OC 插件注入 task_id + 派发指令双保险）。
const reuseAgents = ref<string[]>([])
const subagentList = ref<AgentInfo[]>([])
const subagentOptions = computed(() => subagentList.value)
// 批任务优先级（2026-12-22）：0-100，越大越优先，同优先级按创建时间 FIFO
const priority = ref<number>(0)
// 批并发上限（2026-10-27）：本批同时执行的子任务数，落 ai_execution_budgets；
// null=不限（跟随全局并发 AI_BATCH_CONCURRENCY）
const maxConcurrency = ref<number | null>(null)
// 完成 Webhook（可选）：终态主动 POST；secret 仅用于 HMAC 签名且不回显
const callbackUrl = ref<string>('')
const callbackSecret = ref<string>('')

/** M1.5:AI 提炼——只产出建议并预填表单,登记仍由用户点「创建」确认 */
async function onExtract() {
  if (!prompt.value.trim() || extracting.value) return
  gateEnabled.value = true
  extracting.value = true
  try {
    const { checks } = await extractActionChecks({
      task_text: prompt.value.trim(),
      agent: selectedAgent.value || null,
    })
    // 后端建议已支持 verifier 类型(rubric 装在 effect_spec 里)——按类型预填对应行
    gateChecks.value = checks.map((c): GateCheckEditRow => {
      const isVerifier = String(c.check_type || '') === 'verifier'
      return {
        name: c.name,
        check_type: isVerifier ? 'verifier' : 'tool',
        tool: isVerifier ? '' : (c.tool || 'bash'),
        args_pattern: isVerifier ? '' : c.args_pattern,
        min_count: isVerifier ? 1 : (c.min_count ?? 1),
        subagents: (c.subagents || []).join(', '),
        rubric: isVerifier ? String((c.effect_spec as any)?.rubric || '') : '',
        // 行内部字段缺省:提炼建议一律先按终态期望呈现(checkpoint 需手填 prompt)
        mode: 'post', timing: 'before', prompt: '', max_checks: 1,
        hasAssert: false, assert_tool: '', assert_pattern: '', assert_min_count: 1,
      }
    })
    if (!gateChecks.value.length) ElMessage.warning('AI 未提炼出必经动作,请手动添加')
  } catch (e: any) {
    ElMessage.error(e?.response?.data?.error || 'AI 提炼失败')
  } finally {
    extracting.value = false
  }
}
// 批任务子会话个数上限：后端可配置（AI 设置页），随批任务列表接口下发；
// 拉取失败回落 50 —— 仅作客户端预检，服务端才是准绳
const maxSessions = ref(50)
const provisionRef = ref<string>('')
const uploadSessionId = ref<string>(crypto?.randomUUID?.() ?? Math.random().toString(36).slice(2))

const uploading = ref<{ id: number; name: string; progress: number }[]>([])
const failed = ref<{ id: number; name: string; error: string }[]>([])
let counter = 0

const canCreate = computed(() =>
  name.value.trim() !== '' &&
  prompt.value.trim() !== '' &&
  stagedFiles.value.length > 0 &&
  stagedFiles.value.length <= 50 &&
  !submitting.value
)

async function loadTemplates() {
  try { templates.value = await listTemplates() } catch { /* non-fatal */ }
}

onMounted(async () => {
  await loadTemplates()
  try {
    const r = await listAgents()
    // Only PRIMARY agents can be a session's agent; a subagent picked here makes
    // OpenCode silently produce nothing (batch hangs). Use @mention in the prompt
    // to delegate to a subagent instead.
    agents.value = r.agents
    subagentList.value = r.subagents || []
  } catch { /* non-fatal */ }
  try {
    models.value = (await listModels()).models
  } catch { /* non-fatal */ }
  try {
    maxSessions.value = (await listBatches()).maxSessions ?? 50
  } catch { /* 回落默认值 */ }
  // 门禁策略下拉(2026-10-11 spec §8.2):挂载即预热,每次打开对话框时 watch 再刷新
  loadPolicies()
})

// 每次对话框打开时重新加载模板（确保「管理模板」里新建的内容能立即选到）;
// 门禁策略下拉同点刷新（策略可能在管理页刚增改）
watch(() => props.modelValue, async (visible) => {
  if (visible) {
    await loadTemplates()
    loadPolicies()
  }
})

// P2 §6.2：下拉按「最近使用 → 创建时间」排序，最近用过的排前面
const sortedTemplates = computed(() => [...templates.value].sort((a, b) => {
  const ru = lastUsedAt(b.id) ?? 0
  const rl = lastUsedAt(a.id) ?? 0
  if (ru !== rl) return ru - rl
  return (b.created_at || '').localeCompare(a.created_at || '')
}))

const selectedTemplate = computed(() =>
  templates.value.find(x => x.id === selectedTemplateId.value) ?? null)

function onPickTemplate(id: string | null) {
  const t = templates.value.find(x => x.id === id)
  if (t) {
    prompt.value = t.content
    recordTemplateUse(t.id)  // P2 §6.3：提交前先记录使用（本地），用户仍可继续编辑
  }
}

function handleManageTemplates() {
  emit('manageTemplates')
}

async function onPick(file: any) {
  const rawFile = file.raw as File
  if (stagedFiles.value.length + uploading.value.length >= maxSessions.value) {
    ElMessage.warning(`已达到 ${maxSessions.value} 个文件上限`); return
  }
  const id = ++counter
  uploading.value.push({ id, name: rawFile.name, progress: 0 })
  try {
    const staged = await stagingUpload(rawFile, uploadSessionId.value)
    uploading.value = uploading.value.filter(u => u.id !== id)
    stagedFiles.value.push(staged)
  } catch (e: any) {
    uploading.value = uploading.value.filter(u => u.id !== id)
    failed.value.push({ id, name: rawFile.name, error: e?.message || '上传失败' })
  }
}

function removeFile(f: StagedFile) {
  stagedFiles.value = stagedFiles.value.filter(x => x.path !== f.path)
}
function removeFailed(f: { id: number }) {
  failed.value = failed.value.filter(x => x.id !== f.id)
}

async function submit() {
  if (!canCreate.value) return
  const cbUrl = callbackUrl.value.trim()
  const cbSecret = callbackSecret.value.trim()
  if (cbUrl && !/^https?:\/\//.test(cbUrl)) {
    ElMessage.error('Webhook URL 必须以 http:// 或 https:// 开头')
    return
  }
  if (cbSecret && !cbUrl) {
    ElMessage.warning('填写 Webhook 签名密钥前请先填写 Webhook URL')
    return
  }
  // 判官核对要点长度守卫:超长直接阻断(后端 validate_checks 同口径拒绝,前端先行拦截)
  if (gateEnabled.value && gateChecks.value.some(c => (c.rubric || '').length > 2000)) {
    ElMessage.error('判官核对要点超长（>2000 字）')
    return
  }
  // 动作门禁:至少要有一条"名称+正则/判定要点"齐全的期望,或引用一条门禁策略,
  // 才随请求下发(行结构见 serializeChecks;subagents 填写 = 定向核对)
  let action_checks: any[] | null = null
  if (gateEnabled.value) {
    // 过程检查行守卫(§8.4,后端 validate_checks 同口径 400,前端先行拦截):
    // 提示词必填——命中后要注入给模型
    if (gateChecks.value.some(c => c.mode === 'checkpoint' && c.name.trim()
        && c.args_pattern.trim() && !(c.prompt || '').trim())) {
      ElMessage.error('过程检查行需要填写检查提示词（命中后注入给模型）')
      return
    }
    // 终态兜底断言守卫:勾选后断言工具与 args 正则必填
    if (gateChecks.value.some(c => c.mode === 'checkpoint' && c.hasAssert
        && (!(c.assert_tool || '').trim() || !(c.assert_pattern || '').trim()))) {
      ElMessage.error('终态兜底断言需要填写断言工具与 args 正则')
      return
    }
    action_checks = serializeChecks(gateChecks.value)
    // policy-only 组合(spec §8.2):空批规则 + 已引用门禁策略 = 合法(后端按
    // 策略 ∪ 空批 checks 合并核对)——仅当既无策略引用又无有效规则时才拦;
    // 该组合下 serializeChecks 空数组归一为 null(批规则空缺,纯策略生效)
    if (action_checks.length === 0) {
      if (!gatePolicyId.value) {
        ElMessage.warning('已启用动作门禁,但没有任何一条完整的期望(需要名称与参数正则/判定要点,或引用门禁策略)')
        return
      }
      action_checks = null
    }
  }
  submitting.value = true
  try {
    const payload = {
      name: name.value.trim(),
      prompt: prompt.value.trim(),
      template_id: selectedTemplateId.value,
      agent: selectedAgent.value || null,
      model: selectedModels.value[0] || null,
      models: selectedModels.value.length ? selectedModels.value : null,
      provision_repo: provisionRepo.value.trim() || null,
      provision_ref: provisionRef.value.trim() || null,
      gate_retry: gateEnabled.value ? gateRetry.value : false,
      action_checks,
      subagent_reuse: reuseAgents.value.length ? reuseAgents.value : null,
      priority: priority.value ?? 0,
      max_concurrency: maxConcurrency.value ?? null,
      callback_url: cbUrl || null,
      callback_secret: cbSecret || null,
      files: stagedFiles.value,
      // 引用门禁策略(2026-10-11 spec §8.2):启用门禁且选中才下发(后端键
      // gatePolicyId;undefined 键经 JSON 序列化自动剔除)
      gatePolicyId: gateEnabled.value && gatePolicyId.value ? gatePolicyId.value : undefined,
    }
    const detail = await createBatch(payload)
    if (saveAsTemplate.value && templateName.value.trim()) {
      try {
        await createTemplate(templateName.value.trim(), prompt.value.trim())
      } catch {
        ElMessage.warning('批任务已创建,但模板保存失败')
      }
    }
    emit('created', detail)
    emit('update:modelValue', false)
    reset()
  } catch (e: any) {
    ElMessage.error(e?.response?.data?.error || '创建失败')
  } finally {
    submitting.value = false
  }
}

function reset() {
  name.value = ''
  prompt.value = ''
  selectedTemplateId.value = null
  selectedAgent.value = ''
  selectedModels.value = []
  provisionRepo.value = ''
  provisionRef.value = ''
  gateEnabled.value = false
  gateRetry.value = false
  gatePolicyId.value = ''
  gateChecks.value = []
  reuseAgents.value = []
  priority.value = 0
  maxConcurrency.value = null
  callbackUrl.value = ''
  callbackSecret.value = ''
  stagedFiles.value = []
  saveAsTemplate.value = false
  templateName.value = ''
  uploadSessionId.value = crypto?.randomUUID?.() ?? Math.random().toString(36).slice(2)
  uploading.value = []
  failed.value = []
}
</script>

<style scoped lang="scss">
.batch-create { display: flex; flex-direction: column; gap: 16px; }
.row { display: flex; flex-direction: column; gap: 6px; }
.row label { font-size: 13px; color: var(--el-text-color-secondary); }
.row__inline { display: flex; gap: 8px; align-items: center; }
.row--inline { display: flex; flex-direction: row; gap: 12px; align-items: center; }
.files { list-style: none; padding: 0; margin: 8px 0 0; max-height: 200px; overflow: auto; }
.files li { display: flex; justify-content: space-between; padding: 4px 8px; }
.files__uploading { color: var(--el-text-color-secondary); }
.files__failed { color: var(--el-color-danger); }
.upload :deep(.el-upload-list) { display: none; }
.tpl-preview {
  margin-top: 4px; padding: 8px 10px; font-size: 12px; color: var(--el-text-color-secondary);
  background: var(--el-fill-color-light); border-radius: 6px;
  white-space: pre-wrap; word-break: break-word;
  max-height: 120px; overflow: auto;
}
.tpl-recent { color: var(--el-color-success); font-size: 11px; margin-left: 6px; }
</style>
