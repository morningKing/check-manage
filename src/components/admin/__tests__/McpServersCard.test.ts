import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { h, provide, inject } from 'vue'
import McpServersCard from '@/components/admin/McpServersCard.vue'
import {
  listMcpServers, updateMcpServer, refreshMcpCredential, getInternalMcpHealth,
} from '@/api/aiMcpServers'
import { ElMessage } from 'element-plus'
import type { McpServer } from '@/api/aiMcpServers'

// 只替换 API 函数；credentialOf 这类纯函数保留真实实现
vi.mock('@/api/aiMcpServers', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/aiMcpServers')>()),
  listMcpServers: vi.fn(), createMcpServer: vi.fn(), updateMcpServer: vi.fn(),
  deleteMcpServer: vi.fn(), getInternalMcpHealth: vi.fn(), setInternalMcpEnabled: vi.fn(),
  refreshMcpCredential: vi.fn(),
}))
vi.mock('element-plus', () => ({
  ElMessage: { warning: vi.fn(), success: vi.fn(), error: vi.fn() },
  ElMessageBox: { confirm: vi.fn() },
}))

// EP 控件桩：原生元素直驱 v-model（照抄 McpToolGovernanceDrawer.test.ts 模式）
const button = {
  template: '<button :disabled="disabled || loading" @click="$emit(\'click\')"><slot /></button>',
  props: ['disabled', 'loading'], emits: ['click'],
}
const tableStub = {
  props: ['data'],
  setup(props: any, { slots }: any) {
    provide('stubTableData', props)
    return () => h('div', { class: 'stub-table' }, slots.default?.())
  },
}
// 列桩：对表格的每一行各渲染一次作用域插槽（.stub-cell[data-row]）
const colStub = {
  props: { prop: String, label: String },
  setup(props: any, { slots }: any) {
    const table: any = inject('stubTableData')
    return () => h('div', { class: 'stub-col', 'data-label': props.label },
      (table?.data || []).map((row: McpServer, i: number) => h('div', {
        class: 'stub-cell', 'data-row': String(i),
      }, props.prop ? String(row[props.prop as keyof McpServer] ?? '') : slots.default?.({ row }))))
  },
}
const stubs = {
  'el-card': { template: '<div><slot name="header" /><slot /></div>' },
  'el-button': button,
  'el-switch': {
    template: '<input type="checkbox" :checked="modelValue" @change="$emit(\'change\', $event.target.checked); $emit(\'update:modelValue\', $event.target.checked)" />',
    props: ['modelValue'], emits: ['change', 'update:modelValue'],
  },
  'el-tag': { template: '<span class="stub-tag"><slot /></span>', props: ['type'] },
  'el-table': tableStub,
  'el-table-column': colStub,
  'el-dialog': {
    template: '<div v-if="modelValue" class="stub-dialog"><slot /><slot name="footer" /></div>',
    props: ['modelValue', 'title'],
  },
  'el-form': { template: '<form><slot /></form>' },
  'el-form-item': {
    template: '<div class="stub-form-item"><label>{{ label }}</label><slot /></div>', props: ['label'],
  },
  'el-input': {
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
  'el-radio-group': { template: '<div><slot /></div>' },
  'el-radio-button': { template: '<label><slot /></label>' },
  McpToolGovernanceDrawer: { template: '<div class="stub-gov" />' },
}

const MANAGED: McpServer = {
  id: 'srv-managed', name: 'my-mcp', type: 'remote', url: 'https://mcp.example/mcp',
  command: [], headers: { Authorization: 'Bearer ' + 'x'.repeat(20) }, environment: {}, enabled: true,
  credential: {
    header: 'Authorization', prefix: 'Bearer ',
    refresh: { type: 'command', command: ['python', 'refresh.py'], timeoutSec: 60, extract: 'trim' },
    trigger: 'probe', autoRefresh: { enabled: true, intervalMinutes: 10, leadMinutes: 5 },
    expiresAt: null, version: 3, lastRefreshAt: '2026-12-15T10:00:00+00:00',
    lastRefreshBy: 'llm', lastStatus: 'ok', lastError: null, lastCheckAt: null,
  },
}
const PLAIN: McpServer = {
  id: 'srv-plain', name: 'plain-mcp', type: 'remote', url: 'https://p.example/mcp',
  command: [], headers: {}, environment: {}, enabled: true, credential: {},
}

function mountCard() {
  // v-loading 是 EP 的指令：测试环境不装 EP，注册成空实现
  return mount(McpServersCard, { global: { stubs, directives: { loading: {} } } })
}
const col = (w: ReturnType<typeof mount>, label: string) => w.find(`.stub-col[data-label="${label}"]`)
const row = (w: ReturnType<typeof mount>, label: string, i: number) =>
  col(w, label).findAll('.stub-cell')[i]
const buttonNamed = (scope: { findAll: (s: string) => Array<{ text: () => string, trigger: (e: string) => Promise<void> }> }, text: string) =>
  scope.findAll('button').find((b) => b.text() === text)

describe('McpServersCard · 请求头凭据托管', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    vi.mocked(listMcpServers).mockResolvedValue({
      servers: [structuredClone(MANAGED), structuredClone(PLAIN)],
      internal: { name: 'check-manage', url: 'http://127.0.0.1:3002/mcp', enabled: true },
    })
    vi.mocked(getInternalMcpHealth).mockResolvedValue({ ok: true, latencyMs: 3, url: 'u' })
  })

  it('表格显示托管状态；「刷新」强制跑脚本并重载列表', async () => {
    vi.mocked(refreshMcpCredential).mockResolvedValue({
      id: MANAGED.id, name: MANAGED.name, status: 'refreshed', header: 'Authorization',
      headerValue: '****xxxx', version: 4, expiresAt: null,
      lastRefreshAt: '2026-12-15T11:00:00+00:00', lastRefreshBy: 'user',
    })
    const w = mountCard()
    await flushPromises()
    const managed = row(w, '凭据', 0)
    expect(managed.text()).toContain('托管')
    expect(managed.text()).toContain('v3')
    expect(row(w, '凭据', 1).text()).toBe('—')                 // 未托管的服务没有刷新入口
    expect(row(w, '凭据', 1).find('button').exists()).toBe(false)

    const refresh = buttonNamed(managed, '刷新')!
    await refresh.trigger('click')
    await flushPromises()
    expect(refreshMcpCredential).toHaveBeenCalledWith(MANAGED.id, { force: true })
    expect(listMcpServers).toHaveBeenCalledTimes(2)             // 刷新后重载
    expect(ElMessage.success).toHaveBeenCalled()
  })

  it('刷新失败时提示后端信息，不抛错', async () => {
    vi.mocked(refreshMcpCredential).mockRejectedValue({
      response: { data: { error: '刷新脚本退出码 2：boom' } },
    })
    const w = mountCard()
    await flushPromises()
    await buttonNamed(row(w, '凭据', 0), '刷新')!.trigger('click')
    await flushPromises()
    expect(ElMessage.error).toHaveBeenCalledWith('刷新脚本退出码 2：boom')
  })

  it('编辑弹窗回填凭据配置；保存只带配置键，不带运行态', async () => {
    vi.mocked(updateMcpServer).mockResolvedValue(structuredClone(MANAGED))
    const w = mountCard()
    await flushPromises()
    await buttonNamed(row(w, '操作', 0), '编辑')!.trigger('click')
    const dialog = w.find('.stub-dialog')
    expect((dialog.find('[data-test="cred-header"]').element as HTMLInputElement).value)
      .toBe('Authorization')
    await dialog.find('[data-test="cred-header"]').setValue('X-Api-Key')
    await buttonNamed(dialog, '保存')!.trigger('click')
    await flushPromises()
    const body = vi.mocked(updateMcpServer).mock.calls[0][1] as Record<string, any>
    expect(body.credential.header).toBe('X-Api-Key')
    expect(body.credential.refresh.command).toEqual(['python', 'refresh.py'])
    expect(body.credential).not.toHaveProperty('version')      // 运行态由后端合并
    expect(body.credential).not.toHaveProperty('lastRefreshAt')
  })

  it('未改动的服务保存时不改动凭据配置：仍回传等价的配置（后端按 header 合并运行态）', async () => {
    vi.mocked(updateMcpServer).mockResolvedValue(structuredClone(MANAGED))
    const w = mountCard()
    await flushPromises()
    await buttonNamed(row(w, '操作', 0), '编辑')!.trigger('click')
    await buttonNamed(w.find('.stub-dialog'), '保存')!.trigger('click')
    await flushPromises()
    expect(vi.mocked(updateMcpServer).mock.calls[0][1].credential).toEqual({
      header: 'Authorization', prefix: 'Bearer ',
      refresh: { type: 'command', command: ['python', 'refresh.py'], timeoutSec: 60, extract: 'trim' },
      trigger: 'probe',
      autoRefresh: { enabled: true, intervalMinutes: 10, leadMinutes: 5 },
    })
  })

  it('开启托管但没填请求头或脚本：提示并阻止保存', async () => {
    const w = mountCard()
    await flushPromises()
    await buttonNamed(row(w, '操作', 1), '编辑')!.trigger('click')
    const dialog = w.find('.stub-dialog')
    expect((dialog.find('[data-test="cred-enable"]').element as HTMLInputElement).checked).toBe(false)
    await dialog.find('[data-test="cred-enable"]').setValue(true)
    await buttonNamed(dialog, '保存')!.trigger('click')
    await flushPromises()
    expect(updateMcpServer).not.toHaveBeenCalled()
    expect(ElMessage.warning).toHaveBeenCalled()
  })

  it('「测试脚本」：先保存再试跑（dryRun，不落库）', async () => {
    vi.mocked(updateMcpServer).mockResolvedValue(structuredClone(MANAGED))
    vi.mocked(refreshMcpCredential).mockResolvedValue({
      id: MANAGED.id, name: MANAGED.name, status: 'dry-run', header: 'Authorization',
      headerValue: '****oken', version: 3, expiresAt: null,
      lastRefreshAt: '2026-12-15T10:00:00+00:00', lastRefreshBy: 'llm',
    })
    const w = mountCard()
    await flushPromises()
    await buttonNamed(row(w, '操作', 0), '编辑')!.trigger('click')
    await buttonNamed(w.find('.stub-dialog'), '测试脚本')!.trigger('click')
    await flushPromises()
    expect(updateMcpServer).toHaveBeenCalledTimes(1)             // 先保存当前表单
    expect(refreshMcpCredential).toHaveBeenCalledWith(MANAGED.id, { dryRun: true })
    expect(ElMessage.success).toHaveBeenCalledWith(expect.stringContaining('****oken'))
    expect(w.find('.stub-dialog').exists()).toBe(true)         // 试跑后弹窗保持打开
  })
})
