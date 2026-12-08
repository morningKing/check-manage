/**
 * 自动化与平台管理 MCP 工具 E2E（P0 + P1/P2）。
 *
 * 用例 1（0-LLM）：治理目录与角色矩阵包含全部新工具；新建会话的 /mcp 工具清单
 *                 （/mcps 命令数据源）同样可见——证明注册与治理同步完整。
 * 用例 2（@llm）：真实模型通过 prompt_template_save 建模板 → API 校验落库 →
 *                 工具气泡渲染 → 清理。覆盖「模型 → OpenCode → MCP → Flask
 *                 内部转发 → 真实路由」全链路。
 * 用例 3（@llm）：真实模型调用 backup_list（P2 只读运维工具）并把结果转述给用户。
 */
import fs from 'node:fs'
import { test, expect } from '@playwright/test'
import { AUTH_FILE, api, openChatSession, screenshot, tag, waitFor } from './helpers'

test.setTimeout(600_000)

/** 共享登录态会过期（JWT 有效期约 4h）：UI 用例前用真实登录取新值写回，
 *  避免辅助函数沿用旧 token 被重定向到 /login。 */
async function refreshAuth(request: any) {
  const res = await request.post('/api/auth/login', {
    data: { username: 'admin', password: 'admin123' },
  })
  expect(res.status()).toBe(200)
  const body = await res.json()
  // 前端 getStorage 会 JSON.parse：token 也必须再 JSON 编码（裸 JWT 会静默踢登录）
  fs.writeFileSync(AUTH_FILE, JSON.stringify({
    'check-manage:token': JSON.stringify(body.token),
    'check-manage:userInfo': JSON.stringify(body.user),
  }))
}

const P0_TOOLS = [
  'scan_task_list', 'scan_task_save', 'scan_task_delete', 'scan_task_run',
  'batch_list', 'batch_get', 'batch_create', 'batch_control', 'batch_append',
  'prompt_template_list', 'prompt_template_save', 'prompt_template_delete',
]

const P1P2_TOOLS = [
  'data_page_get', 'data_page_update', 'menu_list', 'menu_save', 'menu_delete',
  'validation_script_list', 'validation_script_save', 'validation_script_delete',
  'validation_script_test',
  'export_script_save', 'export_script_delete', 'export_script_test',
  'orchestration_def_list', 'orchestration_def_get', 'orchestration_publish',
  'orchestration_run', 'orchestration_run_list', 'orchestration_run_get',
  'run_log_tail', 'operation_log_query', 'backup_list', 'backup_create',
  'mcp_server_list', 'mcp_server_save', 'mcp_server_delete',
  'writing_asset_get', 'writing_asset_set',
]

const NEW_TOOLS = [...P0_TOOLS, ...P1P2_TOOLS]

test('治理目录 + 会话工具清单包含自动化/管理工具（0-LLM）', async ({ request }) => {
  const gov = await api(request, 'GET', '/ai/mcp-tools')
  expect(gov.status).toBe(200)
  const groups = gov.json.groups as any[]
  const automation = groups.find(g => g.id === 'automation')
  expect(automation, '应存在 automation 分组').toBeTruthy()
  expect(automation.name).toBe('定时任务与模板')
  expect(groups.find(g => g.id === 'config')?.name).toBe('页面与脚本配置')
  expect(groups.find(g => g.id === 'orchestration')?.name).toBe('编排')
  expect(groups.find(g => g.id === 'ops')?.name).toBe('运维与集成')

  const all = groups.flatMap(g => g.tools)
  for (const name of NEW_TOOLS) {
    const tool = all.find((t: any) => t.name === name)
    expect(tool, `治理目录缺少 ${name}`).toBeTruthy()
  }
  const batchCreate = all.find((t: any) => t.name === 'batch_create')
  expect(batchCreate.access).toBe('write')
  expect(batchCreate.rules.admin).toBe(true)
  // 只读身份看不到写工具（矩阵默认 read-only 语义）
  expect(batchCreate.rules.guest).toBe(false)
  expect(all.find((t: any) => t.name === 'batch_list').rules.guest).toBe(true)
  expect(all.find((t: any) => t.name === 'menu_save').rules.guest).toBe(false)
  expect(all.find((t: any) => t.name === 'run_log_tail').rules.guest).toBe(true)

  const created = await api(request, 'POST', '/ai/chat/sessions', {})
  const sid = created.json.id
  const mcp = await api(request, 'GET', `/ai/chat/sessions/${sid}/mcp`)
  const servers = mcp.json?.servers || []
  const builtin = servers.find((s: any) => s.name === 'check-manage')
  expect(builtin, '应包含内置 check-manage MCP 服务').toBeTruthy()
  const names = (builtin.tools || []).map((t: any) => t.name)
  for (const name of NEW_TOOLS) expect(names).toContain(name)
  await api(request, 'DELETE', `/ai/chat/sessions/${sid}`)
})

test('@llm 模型通过 MCP 保存提示词模板', async ({ page, request }) => {
  const name = tag('TPL')
  const created = await api(request, 'POST', '/ai/chat/sessions', {})
  const sid = created.json.id
  let templateId: string | null = null
  try {
    const sent = await api(request, 'POST', `/ai/chat/sessions/${sid}/messages`, {
      content: '请调用 prompt_template_save 工具新建一个提示词模板：'
             + `name 参数为 "${name}"，content 参数为 "AITEST 自动化探针模板正文"。`
             + '只做这一件事，完成后用一句话确认。',
    })
    expect(sent.status, '发送保存模板指令').toBeLessThan(300)

    const hit = await waitFor(async () => {
      const r = await api(request, 'GET', '/ai/chat/prompt-templates')
      return (r.json || []).find((t: any) => t.name === name) || null
    }, { timeoutMs: 480_000, intervalMs: 5000 })
    templateId = hit.id
    expect(hit.content).toContain('AITEST')

    await refreshAuth(request)
    await openChatSession(page, sid)
    await expect(page.locator('.tool-call').first()).toBeVisible({ timeout: 60_000 })
    await screenshot(page, 'automation-prompt-template-save')
  } finally {
    // 失败也清理，避免重跑撞名/残留模板
    if (!templateId) {
      const r = await api(request, 'GET', '/ai/chat/prompt-templates').catch(() => null)
      const h = (r?.json || []).find((t: any) => t.name === name)
      templateId = h?.id || null
    }
    if (templateId) {
      await api(request, 'DELETE', `/ai/chat/prompt-templates/${templateId}`)
        .catch(() => null)
    }
    await api(request, 'DELETE', `/ai/chat/sessions/${sid}`).catch(() => null)
  }
})

test('@llm 模型通过 MCP 查询备份列表（P2 只读运维）', async ({ page, request }) => {
  const created = await api(request, 'POST', '/ai/chat/sessions', {})
  const sid = created.json.id
  try {
    const sent = await api(request, 'POST', `/ai/chat/sessions/${sid}/messages`, {
      content: '请调用 backup_list 工具查看系统备份列表，然后用一句话告诉我备份总数。'
             + '只做这一件事，不要做别的事情。',
    })
    expect(sent.status, '发送备份查询指令').toBeLessThan(300)

    await waitFor(async () => {
      const r = await api(request, 'GET', `/ai/chat/sessions/${sid}/messages`)
      const text = JSON.stringify(r.json || '')
      return text.includes('backup_list') ? true : null
    }, { timeoutMs: 480_000, intervalMs: 5000 })

    await refreshAuth(request)
    await openChatSession(page, sid)
    await expect(page.locator('.tool-call').first()).toBeVisible({ timeout: 60_000 })
    await screenshot(page, 'automation-backup-list')
  } finally {
    await api(request, 'DELETE', `/ai/chat/sessions/${sid}`).catch(() => null)
  }
})
