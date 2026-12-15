import { describe, it, expect } from 'vitest'
import { mount } from '@vue/test-utils'
import McpCredentialSection from '@/components/admin/McpCredentialSection.vue'
import type { McpCredential } from '@/api/aiMcpServers'

// EP 控件桩：原生元素直驱 v-model（照抄 McpToolGovernanceDrawer.test.ts 模式）
const stubs = {
  'el-switch': {
    template: '<input type="checkbox" :checked="modelValue" @change="$emit(\'update:modelValue\', $event.target.checked)" />',
    props: ['modelValue'], emits: ['update:modelValue'],
  },
  'el-input': {
    // textarea 桩必须是 <textarea>：单行 <input> 会吃掉换行，命令参数就粘成一串
    template: `<textarea v-if="type === 'textarea'" :value="modelValue" @input="$emit('update:modelValue', $event.target.value)"></textarea>
               <input v-else :value="modelValue" @input="$emit('update:modelValue', $event.target.value)" />`,
    props: ['modelValue', 'type'], emits: ['update:modelValue'],
  },
  'el-input-number': {
    template: '<input type="number" :value="modelValue" @input="$emit(\'update:modelValue\', Number($event.target.value))" />',
    props: ['modelValue'], emits: ['update:modelValue'],
  },
  'el-select': {
    template: '<select :value="modelValue" @change="$emit(\'update:modelValue\', $event.target.value)"><slot /></select>',
    props: ['modelValue'], emits: ['update:modelValue'],
  },
  'el-option': { template: '<option :value="value">{{ label }}</option>', props: ['value', 'label'] },
  'el-form': { template: '<form><slot /></form>' },
  'el-form-item': {
    template: '<div class="stub-form-item"><label>{{ label }}</label><slot /></div>', props: ['label'],
  },
}

const STORED: McpCredential = {
  header: 'Authorization', prefix: 'Bearer ',
  refresh: { type: 'command', command: ['python', 'C:/ops/refresh.py'], timeoutSec: 60, extract: 'trim' },
  trigger: 'probe',
  autoRefresh: { enabled: true, intervalMinutes: 15, leadMinutes: 5 },
  // 运行态：只读，编辑时原样带进来，但组件只回传配置键
  expiresAt: '2026-12-15T11:00:00+00:00', version: 3,
  lastRefreshAt: '2026-12-15T10:00:00+00:00', lastRefreshBy: 'scheduler',
  lastStatus: 'ok', lastError: null, lastCheckAt: '2026-12-15T10:50:00+00:00',
}

function mountSection(modelValue: Record<string, any> = {}) {
  return mount(McpCredentialSection, {
    props: { modelValue },
    global: { stubs },
  })
}

const q = (w: ReturnType<typeof mount>, name: string) => w.find(`[data-test="${name}"]`)

/** 最后一次回传的配置（项目的 TS 目标不含 Array.prototype.at，用下标取）。 */
function lastEmit(w: ReturnType<typeof mount>): Record<string, any> {
  const calls = w.emitted('update:modelValue') || []
  return calls[calls.length - 1][0] as Record<string, any>
}

describe('McpCredentialSection', () => {
  it('未启用：只有一个开关，不显示配置项', () => {
    const w = mountSection({})
    expect((q(w, 'cred-enable').element as HTMLInputElement).checked).toBe(false)
    expect(q(w, 'cred-header').exists()).toBe(false)
  })

  it('从已保存的配置回填', () => {
    const w = mountSection(STORED)
    expect((q(w, 'cred-enable').element as HTMLInputElement).checked).toBe(true)
    expect((q(w, 'cred-header').element as HTMLInputElement).value).toBe('Authorization')
    expect((q(w, 'cred-prefix').element as HTMLInputElement).value).toBe('Bearer ')
    expect((q(w, 'cred-command').element as HTMLTextAreaElement).value).toBe('python\nC:/ops/refresh.py')
    expect((q(w, 'cred-trigger').element as HTMLSelectElement).value).toBe('probe')
    expect((q(w, 'cred-auto-enable').element as HTMLInputElement).checked).toBe(true)
    expect((q(w, 'cred-interval').element as HTMLInputElement).value).toBe('15')
    expect(q(w, 'cred-ttl').exists()).toBe(false)              // probe 不需要 TTL
  })

  it('启用并填写后回传配置（不含运行态），默认 probe + 不自动刷新', async () => {
    const w = mountSection({})
    await q(w, 'cred-enable').setValue(true)
    await q(w, 'cred-header').setValue('X-Api-Key')
    await q(w, 'cred-command').setValue('python\nrefresh.py\n--user me')
    const emitted = lastEmit(w)
    expect(emitted).toEqual({
      header: 'X-Api-Key',
      refresh: { type: 'command', command: ['python', 'refresh.py', '--user me'],
                 timeoutSec: 60, extract: 'trim' },
      trigger: 'probe',
      autoRefresh: { enabled: false, intervalMinutes: 10, leadMinutes: 5 },
    })
    expect(emitted).not.toHaveProperty('version')              // 运行态不回传，由平台维护
  })

  it('改已有配置只回传配置键（运行态留给后端合并）', async () => {
    const w = mountSection(STORED)
    await q(w, 'cred-command').setValue('python\nnew-refresh.py')
    const emitted = lastEmit(w)
    expect(emitted.refresh.command).toEqual(['python', 'new-refresh.py'])
    expect(emitted.trigger).toBe('probe')
    expect(emitted.autoRefresh).toEqual({ enabled: true, intervalMinutes: 15, leadMinutes: 5 })
    expect(Object.keys(emitted)).not.toContain('version')
  })

  it('临期触发需要 TTL；JSON 取值带路径', async () => {
    const w = mountSection(STORED)
    await q(w, 'cred-trigger').setValue('expire')
    expect(q(w, 'cred-ttl').exists()).toBe(true)
    await q(w, 'cred-ttl').setValue('120')
    await q(w, 'cred-extract-kind').setValue('json')
    await q(w, 'cred-extract-path').setValue('data.token')
    const emitted = lastEmit(w)
    expect(emitted.trigger).toBe('expire')
    expect(emitted.ttlMinutes).toBe(120)
    expect(emitted.refresh.extract).toBe('json:data.token')
  })

  it('关闭托管回传空对象（= 取消托管）', async () => {
    const w = mountSection(STORED)
    await q(w, 'cred-enable').setValue(false)
    expect(lastEmit(w)).toEqual({})
    expect(q(w, 'cred-header').exists()).toBe(false)
  })
})
