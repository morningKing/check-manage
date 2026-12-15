<!-- 外部 MCP 服务的「请求头凭据托管」配置段（McpServersCard 的编辑弹窗内，仅 remote）。
     v-model 是 credential 配置对象；{} = 未启用/取消托管。运行态（版本、上次刷新）由
     平台维护，这里只回传配置键。脚本的 stdout 就是新的请求头值，界面不展示、不回显。 -->
<template>
  <div class="cred-section">
    <div class="cred-section__head">
      <el-switch data-test="cred-enable" :model-value="enabled" @update:model-value="onToggle" />
      <span class="cred-section__title">请求头凭据托管</span>
      <span class="cred-section__hint">
        凭据会过期时由平台跑脚本取新值；AI 在会话里遇到鉴权失败会自动刷新并重试
      </span>
    </div>

    <el-form v-if="enabled" label-width="104px" class="cred-section__form" @submit.prevent>
      <el-form-item label="凭据请求头" required>
        <el-input data-test="cred-header" v-model="form.header"
                  placeholder="上面「请求头」里会过期的那个键，如 Authorization 或 X-Api-Key" />
      </el-form-item>
      <el-form-item label="值前缀">
        <el-input data-test="cred-prefix" v-model="form.prefix"
                  placeholder="可空。如 Bearer␠（注意末尾空格）——脚本只输出裸值" />
      </el-form-item>
      <el-form-item label="刷新脚本" required>
        <el-input data-test="cred-command" v-model="form.commandText" type="textarea" :rows="3"
                  placeholder="每行一个参数（不经 shell），脚本把新值打印到标准输出。如：&#10;python&#10;C:/ops/refresh_token.py" />
      </el-form-item>
      <el-form-item label="工作目录">
        <el-input data-test="cred-cwd" v-model="form.cwd" placeholder="可空" />
      </el-form-item>
      <el-form-item label="超时(秒)">
        <el-input-number data-test="cred-timeout" v-model="form.timeoutSec" :min="1" :max="300" />
      </el-form-item>
      <el-form-item label="取值方式">
        <el-select data-test="cred-extract-kind" v-model="form.extractKind" style="width: 240px">
          <el-option value="trim" label="整段输出（去首尾空白）" />
          <el-option value="last_line" label="最后一行" />
          <el-option value="json" label="JSON 里的字段" />
        </el-select>
        <el-input v-if="form.extractKind === 'json'" data-test="cred-extract-path"
                  v-model="form.extractPath" style="margin-top: 6px"
                  placeholder="字段路径，如 data.access_token" />
      </el-form-item>
      <el-form-item label="触发方式">
        <el-select data-test="cred-trigger" v-model="form.trigger" style="width: 240px">
          <el-option value="probe" label="探测到失效才刷新（推荐）" />
          <el-option value="expire" label="临近过期时刷新" />
          <el-option value="always" label="每次检查都刷新" />
        </el-select>
      </el-form-item>
      <el-form-item v-if="form.trigger === 'expire'" label="有效期(分)">
        <el-input-number data-test="cred-ttl" v-model="form.ttlMinutes" :min="1" :max="525600" />
      </el-form-item>
      <el-form-item label="自动刷新">
        <el-switch data-test="cred-auto-enable" v-model="form.autoEnabled" />
        <span class="cred-section__hint">平台定时兜底：只更新配置，不打断运行中的会话</span>
      </el-form-item>
      <el-form-item v-if="form.autoEnabled" label="检查间隔(分)">
        <el-input-number data-test="cred-interval" v-model="form.intervalMinutes" :min="1" :max="1440" />
      </el-form-item>
      <el-form-item v-if="form.autoEnabled" label="提前量(分)">
        <el-input-number data-test="cred-lead" v-model="form.leadMinutes" :min="0" :max="1440" />
      </el-form-item>
      <p class="cred-section__note">
        内网或本机地址的 MCP 无法探测失效（安全限制），请选「临近过期」或「每次检查都刷新」。
      </p>
    </el-form>
  </div>
</template>

<script setup lang="ts">
import { reactive, ref, watch } from 'vue'
import type { McpCredential, McpCredentialConfig, McpCredentialInput } from '@/api/aiMcpServers'

const props = withDefaults(defineProps<{ modelValue?: Record<string, any> }>(), {
  modelValue: () => ({}),
})
const emit = defineEmits<{
  (e: 'update:modelValue', value: McpCredentialInput): void
}>()

const enabled = ref(false)
const form = reactive({
  header: '', prefix: '', commandText: '', cwd: '', timeoutSec: 60,
  extractKind: 'trim' as 'trim' | 'last_line' | 'json', extractPath: '',
  trigger: 'probe' as 'probe' | 'expire' | 'always', ttlMinutes: 60,
  autoEnabled: false, intervalMinutes: 10, leadMinutes: 5,
})

/** 从外部值回填：只在不是自己回声时调用（见下面的 watch）。 */
function fill(value: Record<string, any>) {
  const cred = (value || {}) as Partial<McpCredential>
  const refresh = cred.refresh
  const extract = refresh?.extract || 'trim'
  const extractKind = extract.startsWith('json:') ? 'json' : (extract as 'trim' | 'last_line')
  enabled.value = Object.keys(value || {}).length > 0
  Object.assign(form, {
    header: cred.header || '', prefix: cred.prefix || '',
    commandText: (refresh?.command || []).join('\n'), cwd: refresh?.cwd || '',
    timeoutSec: refresh?.timeoutSec ?? 60, extractKind,
    extractPath: extractKind === 'json' ? extract.slice(5) : '',
    trigger: cred.trigger || 'probe', ttlMinutes: cred.ttlMinutes || 60,
    autoEnabled: !!cred.autoRefresh?.enabled,
    intervalMinutes: cred.autoRefresh?.intervalMinutes ?? 10,
    leadMinutes: cred.autoRefresh?.leadMinutes ?? 5,
  })
}

/** 回传的只有配置键：版本、上次刷新等运行态由平台维护，不入参。 */
function build(): McpCredentialInput {
  if (!enabled.value) return {}
  const refresh: Record<string, any> = {
    type: 'command',
    command: form.commandText.split('\n').map((s) => s.trim()).filter(Boolean),
    timeoutSec: form.timeoutSec,
    extract: form.extractKind === 'json' ? `json:${form.extractPath.trim()}` : form.extractKind,
  }
  if (form.cwd.trim()) refresh.cwd = form.cwd.trim()
  const out: Record<string, any> = {
    header: form.header.trim(), refresh, trigger: form.trigger,
    autoRefresh: {
      enabled: form.autoEnabled, intervalMinutes: form.intervalMinutes,
      leadMinutes: form.leadMinutes,
    },
  }
  if (form.prefix) out.prefix = form.prefix
  if (form.trigger === 'expire') out.ttlMinutes = form.ttlMinutes
  return out as McpCredentialConfig
}

function onToggle(value: boolean) {
  enabled.value = value
  emit('update:modelValue', build())
}

// 与父组件同步。父组件回传的值若等于自己刚构建的配置，就是自己的回声——忽略，
// 否则「已开启但还没填请求头」的状态会被 fill() 按 header 为空重新判成关闭。
// 不是回声（弹窗换了一行 / 外部重置）才回填；库里带着运行态，回填后回传一次
// 规范化后的配置：表单只应提交配置键（运行态由后端按 header 合并）。
watch(() => props.modelValue, (value) => {
  const incoming = JSON.stringify(value || {})
  if (incoming === JSON.stringify(build())) return
  fill(value || {})
  const normalized = build()
  if (incoming !== JSON.stringify(normalized)) emit('update:modelValue', normalized)
}, { immediate: true })
watch(form, () => emit('update:modelValue', build()), { deep: true })
</script>

<style scoped>
.cred-section {
  margin: 4px 0 14px;
  padding: 10px 12px;
  border: 1px dashed var(--el-border-color);
  border-radius: 8px;
  background: var(--el-fill-color-lighter);
}

.cred-section__head {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}

.cred-section__title {
  font-weight: 600;
  color: var(--el-text-color-primary);
}

.cred-section__hint {
  font-size: 12px;
  color: var(--el-text-color-secondary);
}

.cred-section__form {
  margin-top: 12px;
}

.cred-section__note {
  margin: 0 0 4px 104px;
  font-size: 12px;
  line-height: 1.5;
  color: var(--el-text-color-secondary);
}
</style>
