import { describe, it, expect, beforeAll, beforeEach, vi } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import EditBatchConfigDialog from '../EditBatchConfigDialog.vue'
import * as chatApi from '@/api/aiChat'
import * as policyApi from '@/api/gatePolicies'

// store 用具名 mock:updateBatchConfig 收集保存 body,断言提交契约
const { updateBatchConfigMock } = vi.hoisted(() => ({ updateBatchConfigMock: vi.fn() }))
vi.mock('@/stores/aiChatBatches', () => ({
  useAiChatBatchesStore: () => ({ updateBatchConfig: updateBatchConfigMock }),
}))
vi.mock('@/api/aiChat')
vi.mock('@/api/gatePolicies')

beforeAll(() => {
  globalThis.ResizeObserver = class { observe(){} unobserve(){} disconnect(){} } as any
})

beforeEach(() => {
  setActivePinia(createPinia())
  vi.clearAllMocks()
  vi.mocked(chatApi.listAgents).mockResolvedValue({ agents: [], subagents: [], default: null })
  // prefill→loadPolicies 走 .then/.catch 链,auto-mock 返回 undefined 会在
  // .then 处同步抛错,必须显式 mockResolvedValue
  vi.mocked(policyApi.listGatePolicies).mockResolvedValue({ policies: [] })
})

const stubs = {
  'el-dialog': { template: '<div><slot /><slot name="footer" /></div>' },
  'el-input':  {
    template: '<input :value="modelValue" @input="$emit(\'update:modelValue\', $event.target.value)" />',
    props: ['modelValue'],
    emits: ['update:modelValue'],
  },
  'el-select': {
    template: '<select><slot /></select>',
    props: ['modelValue'],
    emits: ['update:modelValue'],
  },
  'el-option':   { template: '<option />' },
  'el-checkbox': {
    template: '<input type="checkbox" :checked="modelValue" @change="$emit(\'update:modelValue\', $event.target.checked)" />',
    props: ['modelValue'],
    emits: ['update:modelValue'],
  },
  'el-button': { template: '<button :disabled="disabled" @click="$emit(\'click\')"><slot /></button>', props: ['disabled'], emits: ['click'] },
  'el-input-number': true,
  'el-upload': true,
}

// 批上已有 pre(拦截)行(API/模板直写,mode 键真实存在)+ 一条普通 post 行
const baseBatch = {
  id: 'b1', user_id: 'u', name: 'B1', prompt: 'p', template_id: null,
  agent: null, model: null, status: 'pending', total: 1, done: 0, failed: 0,
  created_at: '', completed_at: null, gate_retry: false,
  action_checks: [
    { name: '禁删产物', mode: 'pre', check_type: 'tool', tool: 'bash',
      args_pattern: 'rm\\s+-rf', min_count: 1,
      apply_to: { input_file_glob: 'docs/**' } },
    { name: '克隆目标仓库', check_type: 'tool', tool: 'bash',
      args_pattern: 'git clone', min_count: 1 },
  ],
} as any

async function mountAndSave(batch: Record<string, unknown> = baseBatch) {
  const w = mount(EditBatchConfigDialog, {
    props: { modelValue: true, batch: batch as any },
    global: { stubs },
  })
  await flushPromises()
  const save = w.findAll('button').find(b => b.text().includes('保存'))!
  await save.trigger('click')
  await flushPromises()
  expect(updateBatchConfigMock).toHaveBeenCalledTimes(1)
  return updateBatchConfigMock.mock.calls[0][1] as { action_checks: any[] }
}

describe('EditBatchConfigDialog 批任务优先级', () => {
  it('预填 priority,保存时显式传给后端', async () => {
    const w = mount(EditBatchConfigDialog, {
      props: { modelValue: true, batch: { ...baseBatch, priority: 37 } },
      global: { stubs },
    })
    await flushPromises()
    expect((w.vm as any).priority).toBe(37)
    const save = w.findAll('button').find(b => b.text().includes('保存'))!
    await save.trigger('click')
    await flushPromises()
    const body = updateBatchConfigMock.mock.calls[0][1] as { priority: number }
    expect(body.priority).toBe(37)
  })

  it('旧批无 priority 时回显 0 并显式传 0', async () => {
    const body = await mountAndSave({ ...baseBatch }) as unknown as { priority: number }
    expect(body.priority).toBe(0)
  })
})

describe('EditBatchConfigDialog 批并发上限', () => {
  it('预填批上的 max_concurrency,保存时显式传给后端', async () => {
    const w = mount(EditBatchConfigDialog, {
      props: { modelValue: true, batch: { ...baseBatch, max_concurrency: 2 } },
      global: { stubs },
    })
    await flushPromises()
    expect((w.vm as any).maxConcurrency).toBe(2)
    const save = w.findAll('button').find(b => b.text().includes('保存'))!
    await save.trigger('click')
    await flushPromises()
    const body = updateBatchConfigMock.mock.calls[0][1] as { max_concurrency: number | null }
    expect(body.max_concurrency).toBe(2)
  })

  it('批未设上限时回显 null,保存传 null(=清除,幂等)', async () => {
    const body = await mountAndSave({ ...baseBatch }) as unknown as { max_concurrency: number | null }
    expect(body.max_concurrency).toBeNull()
  })

  it('多模型:回显批 models(旧批回落 [model]),保存显式传数组;清空传 null+model 兜底', async () => {
    // 新批:models 列表回显
    const w = mount(EditBatchConfigDialog, {
      props: { modelValue: true, batch: { ...baseBatch, models: ['prov/m-a', 'prov/m-b'] } },
      global: { stubs },
    })
    await flushPromises()
    expect((w.vm as any).selectedModels).toEqual(['prov/m-a', 'prov/m-b'])
    const save = w.findAll('button').find(b => b.text().includes('保存'))!
    await save.trigger('click')
    await flushPromises()
    let body = updateBatchConfigMock.mock.calls[0][1] as { models: string[] | null, model: string | null }
    expect(body.models).toEqual(['prov/m-a', 'prov/m-b'])
    expect(body.model).toBe('prov/m-a')

    // 旧批(无 models 列表):回落 [model] 单值兼容回显
    const w2 = mount(EditBatchConfigDialog, {
      props: { modelValue: true, batch: { ...baseBatch, model: 'legacy/m' } },
      global: { stubs },
    })
    await flushPromises()
    expect((w2.vm as any).selectedModels).toEqual(['legacy/m'])

    // 清空多选:models=null + model=null(回到默认模型)
    ;(w.vm as any).selectedModels = []
    await flushPromises()
    const save2 = w.findAll('button').find(b => b.text().includes('保存'))!
    await save2.trigger('click')
    await flushPromises()
    body = updateBatchConfigMock.mock.calls[1][1] as { models: string[] | null, model: string | null }
    expect(body.models).toBeNull()
    expect(body.model).toBeNull()
  })
})

describe('EditBatchConfigDialog pre 规则行 round-trip', () => {
  it('回填保留 mode:pre,保存时 deny 行原样透传(apply_to 不丢,post 行契约不变)', async () => {
    const body = await mountAndSave()
    expect(body.action_checks).toEqual([
      // pre 行:mode 键原样保留 + raw 上的未建模键透传——不降级成 post
      { name: '禁删产物', mode: 'pre', check_type: 'tool', tool: 'bash',
        args_pattern: 'rm\\s+-rf', min_count: 1,
        apply_to: { input_file_glob: 'docs/**' } },
      // post 行:与批创建对话框同一套 serializeChecks(共享 GateCheckRows)后
      // 显式携带 check_type:'tool'(后端缺省即 tool,仅键面更明确)
      { name: '克隆目标仓库', check_type: 'tool', tool: 'bash',
        args_pattern: 'git clone', min_count: 1 },
    ])
  })

  it('pre 行编辑后保存:编辑值生效,mode:pre 与 apply_to 仍保留', async () => {
    const w = mount(EditBatchConfigDialog, {
      props: { modelValue: true, batch: baseBatch },
      global: { stubs },
    })
    await flushPromises()
    ;(w.vm as any).gateChecks[0].name = '禁删产物 v2'
    ;(w.vm as any).gateChecks[0].min_count = 3
    await flushPromises()
    const save = w.findAll('button').find(b => b.text().includes('保存'))!
    await save.trigger('click')
    await flushPromises()
    expect(updateBatchConfigMock).toHaveBeenCalledTimes(1)
    const body = updateBatchConfigMock.mock.calls[0][1] as { action_checks: any[] }
    expect(body.action_checks[0]).toEqual({
      name: '禁删产物 v2', mode: 'pre', check_type: 'tool', tool: 'bash',
      args_pattern: 'rm\\s+-rf', min_count: 3,
      apply_to: { input_file_glob: 'docs/**' },
    })
  })
})

describe('EditBatchConfigDialog 完成 Webhook', () => {
  it('回填 callback_url,密钥不回显;保存可更新 URL/密钥,留空密钥保持不变,清空 URL 传 null', async () => {
    updateBatchConfigMock.mockResolvedValue({ batch: {}, sessions: [] })
    const secret = ['unit', 'webhook', crypto.randomUUID()].join('-')
    const w = mount(EditBatchConfigDialog, {
      props: {
        modelValue: true,
        batch: { ...baseBatch, callback_url: 'https://hooks.example.test/old' },
      },
      global: { stubs },
    })
    await flushPromises()
    expect((w.vm as any).callbackUrl).toBe('https://hooks.example.test/old')
    expect((w.vm as any).callbackSecret).toBe('')

    const save = () => w.findAll('button').find(b => b.text().includes('保存'))!
    await w.find('input[data-test="edit-callback-url"]')
      .setValue('https://hooks.example.test/new')
    await w.find('input[data-test="edit-callback-secret"]').setValue(secret)
    await save().trigger('click')
    await flushPromises()
    expect(updateBatchConfigMock).toHaveBeenCalledTimes(1)
    let body = updateBatchConfigMock.mock.calls[0][1] as Record<string, unknown>
    expect(body.callback_url).toBe('https://hooks.example.test/new')
    expect(body.callback_secret).toBe(secret)

    // 密钥输入留空再次保存：只传 callback_url，后端保留已有密钥
    updateBatchConfigMock.mockClear()
    await w.find('input[data-test="edit-callback-secret"]').setValue('')
    await save().trigger('click')
    await flushPromises()
    expect(updateBatchConfigMock).toHaveBeenCalledTimes(1)
    body = updateBatchConfigMock.mock.calls[0][1] as Record<string, unknown>
    expect(body.callback_url).toBe('https://hooks.example.test/new')
    expect('callback_secret' in body).toBe(false)

    // 清空 URL 保存：callback_url=null（后端同时清密钥）
    updateBatchConfigMock.mockClear()
    await w.find('input[data-test="edit-callback-url"]').setValue('')
    await save().trigger('click')
    await flushPromises()
    expect(updateBatchConfigMock).toHaveBeenCalledTimes(1)
    body = updateBatchConfigMock.mock.calls[0][1] as Record<string, unknown>
    expect(body.callback_url).toBeNull()
    expect('callback_secret' in body).toBe(false)
  })

  it('非法 Webhook URL 阻止保存', async () => {
    const w = mount(EditBatchConfigDialog, {
      props: { modelValue: true, batch: { ...baseBatch, callback_url: '' } },
      global: { stubs },
    })
    await flushPromises()
    await w.find('input[data-test="edit-callback-url"]')
      .setValue('ftp://hooks.example.test/bad')
    const save = w.findAll('button').find(b => b.text().includes('保存'))!
    await save.trigger('click')
    await flushPromises()
    expect(updateBatchConfigMock).not.toHaveBeenCalled()
  })
})
