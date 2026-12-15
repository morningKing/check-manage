/**
 * 外部 MCP「请求头凭据托管」E2E（2026-12-15）——真实链路，全程不烧 LLM。
 *
 * 真实的部分：前端 5173 / 后端 3002 / 内置 MCP 3003 / 真实 OpenCode serve /
 * 真实刷新脚本（node 子进程，由后端 subprocess 启动）。只有上游 MCP 服务是测试
 * 内起的 Node 桩：streamable HTTP JSON-RPC，按 Authorization 头校验「令牌文件」
 * 内容——轮转令牌文件即模拟凭据过期。模型那一侧用内置 MCP 的 JSON-RPC
 * tools/call 直驱（模型遇鉴权失败时调的就是 mcp_credential_refresh）。
 *
 * 覆盖：
 *  1. 自愈全链路：上游 401 → 会话里该服务 failed → 内置工具刷新（真脚本）→
 *     写回 headers → 工作区 opencode.json 改写 + OC 运行时推送 → connected；
 *     原始凭据不回给模型（脱敏）；管理端刷新不推送、模型路径复推；dry-run
 *     不落库；失败信息不含密钥；内置 check-manage / 未知服务的护栏。
 *  2. 管理界面：托管标签与版本、立即刷新、编辑弹窗凭据段、「测试脚本」。
 *  3. 平台兜底：定时调度器跑脚本更新库配置，且不改运行中会话的工作区
 *     （推送只发生在回合边界，见 docs/superpowers/specs 的凭据设计）。
 */
import { test, expect } from '@playwright/test'
import type { APIRequestContext, Page } from '@playwright/test'
import crypto from 'node:crypto'
import fs from 'node:fs'
import http from 'node:http'
import os from 'node:os'
import path from 'node:path'
import { AUTH_FILE, api, gotoWithAuth, screenshot, waitFor } from './helpers'
import { dbSeed } from './batch/toolbox'

test.setTimeout(180_000)

test.beforeAll(() => {
  // 上一次中断的跑批可能留下测试服务（本套件一律 e2e-cred- 前缀）：先清掉，重跑幂等。
  // 注意：worker 只有 1 个、本前缀只属于本文件，不会误删其它用例的数据。
  dbSeed("DELETE FROM ai_mcp_servers WHERE name LIKE 'e2e-cred-%'")
})

// ─────────────────────────── 上游 MCP 桩 ───────────────────────────

interface StubUpstream {
  url: string
  tokenFile: string
  printScript: string
  /** 当前有效令牌（= 令牌文件内容） */
  token: string
  calls: { auth: string | undefined, ok: boolean }[]
  rotate(next: string): void
  close(): Promise<void>
}

/** 刷新脚本本体：把令牌文件内容打到 stdout（真实 node 进程，argv 不经 shell）。 */
const PRINT_TOKEN_JS = "process.stdout.write(require('fs').readFileSync(process.argv[2], 'utf8').trim())"

async function startStubUpstream(): Promise<StubUpstream> {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'mcp-cred-e2e-'))
  const tokenFile = path.join(dir, 'token.txt')
  const printScript = path.join(dir, 'print-token.js')
  const state = { token: 'tok-' + crypto.randomBytes(8).toString('hex') }
  fs.writeFileSync(tokenFile, state.token)
  fs.writeFileSync(printScript, PRINT_TOKEN_JS)
  const calls: { auth: string | undefined, ok: boolean }[] = []

  const server = http.createServer((req, res) => {
    let body = ''
    req.on('data', (chunk) => { body += chunk })
    req.on('end', () => {
      if (req.method !== 'POST') {
        res.writeHead(405, { Allow: 'POST' })
        res.end()
        return
      }
      const auth = req.headers.authorization
      const expected = 'Bearer ' + fs.readFileSync(tokenFile, 'utf8').trim()
      const ok = auth === expected
      calls.push({ auth, ok })
      if (!ok) {
        // 与真实上游一致：401 + 错误体（模型侧只能看到这段文本，看不到状态码）
        res.writeHead(401, { 'content-type': 'application/json' })
        res.end(JSON.stringify({ error: 'Unauthorized: token expired' }))
        return
      }
      let msg: any = {}
      try { msg = JSON.parse(body || '{}') } catch { /* 非 JSON 当通知处理 */ }
      if (msg.id === undefined) {           // notifications/initialized 等
        res.writeHead(202)
        res.end()
        return
      }
      let result: any = {}
      if (msg.method === 'initialize') {
        result = {
          protocolVersion: '2025-06-18', capabilities: { tools: {} },
          serverInfo: { name: 'e2e-cred-upstream', version: '1.0' },
        }
      } else if (msg.method === 'tools/list') {
        result = { tools: [{ name: 'ping', description: 'ping', inputSchema: { type: 'object', properties: {} } }] }
      } else if (msg.method === 'tools/call') {
        result = { content: [{ type: 'text', text: 'pong' }], isError: false }
      }
      res.writeHead(200, { 'content-type': 'application/json' })
      res.end(JSON.stringify({ jsonrpc: '2.0', id: msg.id, result }))
    })
  })
  await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve))
  const port = (server.address() as any).port

  return {
    url: `http://127.0.0.1:${port}/mcp`,
    tokenFile,
    printScript,
    get token() { return state.token },
    calls,
    rotate(next: string) {
      state.token = next
      fs.writeFileSync(tokenFile, next)
    },
    close: () => new Promise<void>((resolve, reject) => {
      server.closeAllConnections?.()
      server.close((err) => (err ? reject(err) : resolve()))
    }),
  }
}

// ─────────────────────────── 服务/会话助手 ───────────────────────────

interface ManagedOpts {
  trigger?: 'probe' | 'expire' | 'always'
  auto?: boolean
  refreshCommand?: string[]
}

/** 建一个远程服务：headers 里是失效值，credential 指向真实刷新脚本。 */
async function registerManagedServer(
  request: APIRequestContext, stub: StubUpstream, tagText: string, opts: ManagedOpts = {},
): Promise<{ id: string, name: string, stale: string }> {
  const name = `e2e-cred-${tagText}-${crypto.randomBytes(3).toString('hex')}`
  const stale = 'stale-' + crypto.randomBytes(6).toString('hex')
  const r = await api(request, 'POST', '/ai/mcp-servers', {
    name,
    type: 'remote',
    url: stub.url,
    command: [],
    headers: { Authorization: 'Bearer ' + stale },
    environment: {},
    enabled: true,
    credential: {
      header: 'Authorization',
      prefix: 'Bearer ',
      refresh: {
        type: 'command',
        command: opts.refreshCommand ?? [process.execPath, stub.printScript, stub.tokenFile],
        timeoutSec: 30,
        extract: 'trim',
      },
      trigger: opts.trigger ?? 'probe',
      autoRefresh: { enabled: !!opts.auto, intervalMinutes: 1, leadMinutes: 0 },
    },
  })
  expect(r.status, JSON.stringify(r.json)?.slice(0, 400)).toBe(201)
  return { id: r.json.id, name, stale }
}

async function findServerRow(request: APIRequestContext, name: string): Promise<any> {
  const r = await api(request, 'GET', '/ai/mcp-servers')
  return (r.json?.servers || []).find((s: any) => s.name === name)
}

/** 会话里该服务在 OpenCode 侧的状态（failed / connected / needs_auth …）。 */
async function serverStatus(request: APIRequestContext, sid: string, name: string): Promise<string | undefined> {
  const r = await api(request, 'GET', `/ai/chat/sessions/${sid}/mcp`)
  return (r.json?.servers || []).find((s: any) => s.name === name)?.status
}

function readEntry(workspacePath: string, name: string): any {
  const cfg = JSON.parse(fs.readFileSync(path.join(workspacePath, 'opencode.json'), 'utf-8'))
  return (cfg.mcp || {})[name]
}

/** 会话内侧 MCP（3003）的 JSON-RPC：stateless streamable HTTP，取末个 SSE 帧。 */
function rpcFor(request: APIRequestContext, token: string) {
  const url = `http://127.0.0.1:3003/mcp?token=${token}`
  return async (method: string, params: Record<string, unknown>) => {
    const res = await request.fetch(url, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'Accept': 'application/json, text/event-stream',
      },
      data: JSON.stringify({ jsonrpc: '2.0', id: 1, method, params }),
    })
    expect(res.status()).toBe(200)
    const text = await res.text()
    const frames = text.split('\n').filter((l) => l.startsWith('data:'))
    expect(frames.length, `SSE 帧存在: ${text.slice(0, 300)}`).toBeGreaterThan(0)
    return JSON.parse(frames[frames.length - 1].slice(5).trim())
  }
}

/** 工具返回体（handler 抛错的两种承载方式都归一成对象）。 */
function toolPayload(r: any): any {
  const text = r?.result?.content?.[0]?.text ?? r?.error?.message ?? ''
  try { return JSON.parse(text) } catch { return { _text: text } }
}

async function cleanup(request: APIRequestContext, serverIds: string[], sid: string | null,
                       workspace: string): Promise<void> {
  for (const id of serverIds) {
    try { await api(request, 'DELETE', `/ai/mcp-servers/${id}`) } catch { /* 尽力清理 */ }
  }
  if (sid) {
    try { await api(request, 'POST', `/ai/chat/sessions/${sid}/close`, {}) } catch { /* 同上 */ }
    try { dbSeed(`DELETE FROM ai_chat_sessions WHERE id = '${sid}'`) } catch { /* 同上 */ }
  }
  if (workspace) {
    try { fs.rmSync(workspace, { recursive: true, force: true }) } catch { /* 工作区可能已被清 */ }
  }
}

// ─────────────────────────── 用例 ───────────────────────────

test('真实链路自愈：上游 401 → 内置工具刷新脚本 → 工作区改写 + OC 热重连', async ({ request }) => {
  const stub = await startStubUpstream()
  const serverIds: string[] = []
  let sid: string | null = null
  let workspace = ''
  try {
    const t1 = stub.token
    const managed = await registerManagedServer(request, stub, 'heal')
    serverIds.push(managed.id)

    const created = await api(request, 'POST', '/ai/chat/sessions', {})
    expect(created.status).toBe(201)
    sid = created.json.id
    workspace = created.json.workspacePath

    // 工作区条目：失效凭据 + oauth:false（否则 401 会被解释成 OAuth 需求而非失败）
    const entry0 = readEntry(workspace, managed.name)
    expect(entry0.headers.Authorization).toBe('Bearer ' + managed.stale)
    expect(entry0.oauth).toBe(false)

    // 首次访问即连接：上游 401 → failed（该服务的工具因此不在工具列表里）
    const status0 = await waitFor(async () => {
      const s = await serverStatus(request, sid!, managed.name)
      return s && s !== 'pending' && s !== 'connecting' ? s : null
    }, { timeoutMs: 40_000, intervalMs: 1000 })
    expect(status0).toBe('failed')

    const token = dbSeed(
      `SELECT session_token FROM ai_chat_sessions WHERE id='${sid}'`)[0][0] as string
    const rpc = rpcFor(request, token)

    // ① 模型遇鉴权失败 → 调内置工具（真脚本 → 写回 headers → 推给本会话）
    const r1 = await rpc('tools/call',
      { name: 'mcp_credential_refresh', arguments: { server: managed.name } })
    expect(r1.result?.isError, JSON.stringify(r1).slice(0, 500)).toBeFalsy()
    const p1 = toolPayload(r1)
    expect(p1).toMatchObject({
      ok: true, status: 'refreshed', version: 1, header: 'Authorization',
      session: { pushed: true, status: 'connected' },
    })
    expect(p1.headerValue).toBe('****' + t1.slice(-4))       // 只给脱敏值
    expect(p1.next).toContain('重连成功')
    expect(JSON.stringify(r1)).not.toContain(t1)             // 原始凭据不回给模型

    // ② 三处一致：库 / 工作区文件 / OpenCode 运行时
    const row = await findServerRow(request, managed.name)
    expect(row.headers.Authorization).toBe('Bearer ' + t1)
    expect(row.credential).toMatchObject({ version: 1, lastRefreshBy: 'llm', lastStatus: 'ok' })
    const entry1 = readEntry(workspace, managed.name)
    expect(entry1.headers.Authorization).toBe('Bearer ' + t1)
    expect(entry1.oauth).toBe(false)
    expect(await serverStatus(request, sid, managed.name)).toBe('connected')

    // ③ mcp_server_list 给模型的只是摘要（无值无脚本）
    const list = toolPayload(await rpc('tools/call', { name: 'mcp_server_list', arguments: {} }))
    const listed = (list.servers || []).find((s: any) => s.name === managed.name)
    expect(listed.credential).toMatchObject({ version: 1, lastStatus: 'ok', autoRefresh: false })
    expect(JSON.stringify(list)).not.toContain(t1)

    // ④ 轮转 = 旧值失效；管理端立即刷新只更新配置，不推送运行中的会话
    const t2 = 'tok-' + crypto.randomBytes(8).toString('hex')
    stub.rotate(t2)
    const adm = await api(request, 'POST',
      `/ai/mcp-servers/${managed.id}/credential/refresh`, { force: true })
    expect(adm.status).toBe(200)
    expect(adm.json).toMatchObject({ status: 'refreshed', version: 2, lastRefreshBy: 'user' })
    expect(adm.json.session).toBeUndefined()
    expect(readEntry(workspace, managed.name).headers.Authorization).toBe('Bearer ' + t1)

    // ⑤ 模型再次失败 → 再调工具：冷却窗口内不重复跑脚本，但把库里当前值推给会话
    const r3 = await rpc('tools/call',
      { name: 'mcp_credential_refresh', arguments: { server: managed.name } })
    const p3 = toolPayload(r3)
    expect(p3).toMatchObject({
      ok: true, status: 'cooldown', version: 2,
      session: { pushed: true, status: 'connected' },
    })
    expect(readEntry(workspace, managed.name).headers.Authorization).toBe('Bearer ' + t2)
    expect(await serverStatus(request, sid, managed.name)).toBe('connected')

    // ⑥ 「测试脚本」：dryRun 只试跑不落库
    const dry = await api(request, 'POST',
      `/ai/mcp-servers/${managed.id}/credential/refresh`, { dryRun: true })
    expect(dry.status).toBe(200)
    expect(dry.json).toMatchObject({
      status: 'dry-run', version: 2, headerValue: '****' + t2.slice(-4),
    })
    expect((await findServerRow(request, managed.name)).credential.version).toBe(2)

    // ⑦ 护栏：内置服务不能刷、未知服务报错
    const own = await rpc('tools/call',
      { name: 'mcp_credential_refresh', arguments: { server: 'check-manage' } })
    expect(JSON.stringify(own)).toContain('不能通过本工具刷新')
    const unknown = await rpc('tools/call',
      { name: 'mcp_credential_refresh', arguments: { server: 'e2e-no-such-mcp' } })
    expect(JSON.stringify(unknown)).toContain('外部 MCP 服务不存在')

    // ⑧ 脚本失败：错误只带退出码与 stderr 尾巴，不含任何凭据；状态记 failed
    const failScript = path.join(path.dirname(stub.tokenFile), 'fail.js')
    fs.writeFileSync(failScript, "process.stderr.write('boom: no token'); process.exit(3)")
    const bad = await registerManagedServer(request, stub, 'fail',
      { refreshCommand: [process.execPath, failScript] })
    serverIds.push(bad.id)
    const rf = await api(request, 'POST',
      `/ai/mcp-servers/${bad.id}/credential/refresh`, { force: true })
    expect(rf.status).toBe(400)
    expect(rf.json.error).toContain('退出码 3')
    expect(rf.json.error).toContain('boom')
    expect(rf.json.error).not.toContain(stub.token)
    const badRow = await findServerRow(request, bad.name)
    expect(badRow.credential.lastStatus).toBe('failed')
    expect(badRow.credential.lastError).toContain('退出码')
    const failViaTool = await rpc('tools/call',
      { name: 'mcp_credential_refresh', arguments: { server: bad.name } })
    expect(JSON.stringify(failViaTool)).toContain('退出码 3')
    expect(JSON.stringify(failViaTool)).not.toContain(stub.token)
  } finally {
    await cleanup(request, serverIds, sid, workspace)
    await stub.close()
  }
})

test('管理界面：托管标签/版本、立即刷新、编辑弹窗凭据段、测试脚本', async ({ page, request }) => {
  const stub = await startStubUpstream()
  const serverIds: string[] = []
  try {
    const managed = await registerManagedServer(request, stub, 'ui')
    serverIds.push(managed.id)

    await openAdminMcpTab(page, request)
    const row = page.locator('.oc-runtime .mcp-card .el-table__row')
      .filter({ hasText: managed.name })
    await expect(row).toBeVisible({ timeout: 20_000 })
    await expect(row.locator('.cred-cell')).toContainText('托管')
    await expect(row.locator('.cred-cell')).toContainText('v0')

    // 「刷新」= force 跑脚本：失效值 → 真值，版本 +1
    // （EP 对两字中文按钮自动插空格，按可访问名匹配要用 /刷\s*新/）
    await row.getByRole('button', { name: /刷\s*新/ }).click()
    await expect(page.locator('.el-message').filter({ hasText: '已刷新：Authorization' }))
      .toBeVisible({ timeout: 15_000 })
    await expect(row.locator('.cred-cell')).toContainText('v1', { timeout: 15_000 })
    await screenshot(page, 'mcp-credential-list')

    // 编辑弹窗：凭据段回填（值不回显，脚本命令可见但不含密钥）
    await row.getByRole('button', { name: /编\s*辑/ }).click()
    const dialog = page.locator('.el-dialog').filter({ hasText: '编辑 MCP 服务' })
    await expect(dialog).toBeVisible()
    const headerInput = dialog.locator('[data-test="cred-header"]')
    expect(await inputValue(headerInput)).toBe('Authorization')
    expect(await inputValue(dialog.locator('[data-test="cred-command"]')))
      .toContain('print-token.js')
    // el-select / el-switch 的 data-test 落位随 EP 版本而变：取最近组件根看渲染结果
    expect(await componentText(dialog.locator('[data-test="cred-trigger"]'), '.el-select'))
      .toContain('探测到失效才刷新')
    expect(await switchChecked(dialog.locator('[data-test="cred-auto-enable"]'))).toBe(false)

    // 「测试脚本」：先保存再 dryRun 试跑，成功提示里只有脱敏值
    await dialog.getByRole('button', { name: '测试脚本' }).click()
    const okMsg = page.locator('.el-message').filter({ hasText: '脚本可用' })
    await expect(okMsg).toBeVisible({ timeout: 15_000 })
    await expect(okMsg).toContainText('****' + stub.token.slice(-4))
    await screenshot(page, 'mcp-credential-dialog')
    await dialog.getByRole('button', { name: /取\s*消/ }).click()
  } finally {
    await cleanup(request, serverIds, null, '')
    await stub.close()
  }
})

test('平台兜底：定时调度器跑脚本更新配置，不推送运行中的会话', async ({ request }) => {
  const stub = await startStubUpstream()
  const serverIds: string[] = []
  let sid: string | null = null
  let workspace = ''
  try {
    // always + 1 分钟间隔：下一个 tick 即到期（不依赖上游探测——本机地址在安全
    // 限制下不可探测，这也正是「平台兜底」要覆盖的部署形态）
    const managed = await registerManagedServer(request, stub, 'sched',
      { trigger: 'always', auto: true })
    serverIds.push(managed.id)

    // 先建会话拿到工作区快照：调度器只改库，工作区必须保持旧值（回合边界才对齐）
    const created = await api(request, 'POST', '/ai/chat/sessions', {})
    sid = created.json.id
    workspace = created.json.workspacePath
    expect(readEntry(workspace, managed.name).headers.Authorization)
      .toBe('Bearer ' + managed.stale)

    const bumped = await waitFor(async () => {
      const srv = await findServerRow(request, managed.name)
      return srv && (srv.credential?.version ?? 0) >= 1 ? srv : null
    }, { timeoutMs: 150_000, intervalMs: 3000 })
    expect(bumped.headers.Authorization).toBe('Bearer ' + stub.token)
    expect(bumped.credential).toMatchObject({ lastRefreshBy: 'scheduler', lastStatus: 'ok' })
    expect(bumped.credential.lastCheckAt).toBeTruthy()

    expect(readEntry(workspace, managed.name).headers.Authorization)
      .toBe('Bearer ' + managed.stale)
  } finally {
    await cleanup(request, serverIds, sid, workspace)
    await stub.close()
  }
})

// ─────────────────────────── UI 助手 ───────────────────────────

/**
 * 刷新共享登录态（e2e/.auth/admin.json）。过期时不要走 UI 登录：gotoWithAuth
 * 的 addInitScript 每次导航都会把过期 token 重新注入 localStorage，SPA 守卫
 * 与 401 拦截器会互相弹成导航循环。直接用 API 换新 token，写回与前端
 * setStorage 相同的格式（值再 JSON 编码一次）。
 */
async function refreshAuthFile(request: APIRequestContext): Promise<void> {
  const res = await request.post('/api/auth/login',
    { data: { username: 'admin', password: 'admin123' } })
  expect(res.status()).toBe(200)
  const body = await res.json()
  fs.writeFileSync(AUTH_FILE, JSON.stringify({
    'check-manage:token': JSON.stringify(body.token),
    'check-manage:userInfo': JSON.stringify(body.user),
  }))
}

/** 打开「AI 设置 → 运行时 → MCP 服务」页签（先刷新共享登录态）。 */
async function openAdminMcpTab(page: Page, request: APIRequestContext): Promise<void> {
  await refreshAuthFile(request)
  await gotoWithAuth(page, '/admin/ai-settings?tab=runtime')
  // 运行时页自身的 el-tabs 嵌在壳层 pane 内 —— 用 .oc-runtime 限定
  await page.locator('.oc-runtime .el-tabs__item').filter({ hasText: 'MCP 服务' })
    .click({ timeout: 30_000 })
  await expect(page.locator('.oc-runtime .mcp-card')).toBeVisible({ timeout: 20_000 })
}

/** EP 2.13 把非 prop 属性落到内部原生控件上；两种落位都兼容。 */
async function inputValue(locator: import('@playwright/test').Locator): Promise<string> {
  return await locator.evaluate((el: any) =>
    (typeof el.value === 'string' ? el.value : el.querySelector('input,textarea')?.value) ?? '')
}

/** 组件的可见文本：data-test 可能落在控件内部，也可能落在组件根上。 */
async function componentText(
  locator: import('@playwright/test').Locator, rootSelector: string,
): Promise<string> {
  return await locator.evaluate(
    (el: any, sel: string) => (el.closest(sel) || el).textContent || '', rootSelector)
}

/** el-switch 是否打开：看组件根上的 is-checked 类（真身不是原生 checkbox）。 */
async function switchChecked(locator: import('@playwright/test').Locator): Promise<boolean> {
  return await locator.evaluate((el: any) => {
    const root = el.closest('.el-switch') || el
    return root.classList.contains('is-checked') ||
      (typeof el.checked === 'boolean' && el.checked)
  })
}
