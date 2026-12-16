/**
 * AI 会话分叉（2026-12-01 fork design）：消息级「从这里分叉」真实链路。
 *
 * 用例 1（0-LLM，replay 降级路径）：DB 种一个没有 OC 会话的普通会话 +
 *   临时工作区 → 在 assistant 消息上分叉 → 服务端复制工作区 + 新建空 OC
 *   会话 + 复制消息（context_replay_pending）→ 新会话自动打开、血缘 chip、
 *   源会话零改动、工作区文件与独立 opencode.json 落位。
 * 用例 2（@llm，native 路径）：真模型跑一个回合 → 分叉 assistant → 断言
 *   作业 mode='native'（OC fork + move 成功）且新会话窗口一致。
 *
 * 数据纪律：标题全部 AITEST-SESSV2 前缀（cleanupSessionsByPrefix 兜底）；
 * 工作区用临时目录，用例结束删除会话（连带清 fork 工作区）。
 */
import { expect, test } from '@playwright/test'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { adminToken, openChatSession } from './helpers'
import { seedPlainSession, cleanupSessionsByPrefix } from './db-helpers'
import { dbSeed } from './batch/toolbox'

const FORK_BTN = '[data-test="fork-msg"]'
const LINEAGE = '[data-test="fork-lineage"]'

function forkJobRow(sourceSid: string) {
  const rows = dbSeed(
    `SELECT f.status, f.mode, f.new_session_id, s.workspace_path
     FROM ai_chat_session_forks f
     JOIN ai_chat_sessions s ON s.id = f.new_session_id
     WHERE f.source_session_id = '${sourceSid}'
     ORDER BY f.created_at DESC LIMIT 1`)
  return rows[0] ? {
    status: rows[0][0], mode: rows[0][1],
    newSessionId: rows[0][2], workspacePath: rows[0][3],
  } : null
}

function messageCount(sid: string): number {
  return Number(dbSeed(
    `SELECT count(*) FROM ai_chat_messages WHERE session_id = '${sid}'`)[0][0])
}

test.describe.serial('AI 会话分叉', () => {
  test.afterAll(() => { cleanupSessionsByPrefix() })

  test('TC-FORK-01 0-LLM：assistant 消息分叉 → replay 新会话 + 工作区复制', async ({ page, request }) => {
    test.setTimeout(240_000)
    // 临时工作区：带 uploads 文件 + 一个「源内容」文件（验证复制保真）
    const srcWs = fs.mkdtempSync(path.join(os.tmpdir(), 'e2e-fork-ws-'))
    fs.mkdirSync(path.join(srcWs, 'uploads'), { recursive: true })
    fs.writeFileSync(path.join(srcWs, 'uploads', 'a.txt'), 'attachment-内容', 'utf-8')
    fs.writeFileSync(path.join(srcWs, 'code.py'), 'print("keep me")', 'utf-8')
    const sid = await seedPlainSession({
      key: 'fork-replay', status: 'active', workspacePath: srcWs,
      messages: [
        { role: 'user', text: '第一问' },
        { role: 'assistant', text: '第一答' },
        { role: 'user', text: '第二问' },
        { role: 'assistant', text: '第二答' },
      ],
    })

    await openChatSession(page, sid)
    // 等消息渲染 + 操作条出现（hover 操作条一直存在于 DOM）
    await expect(page.locator('.msg--assistant')).toHaveCount(2, { timeout: 60_000 })
    const forkBtn = page.locator('.msg--assistant').last().locator(FORK_BTN)
    await expect(forkBtn).toBeVisible({ timeout: 15_000 })
    await forkBtn.click()
    // 确认弹窗（角色语义：assistant=保留到该回答结束）
    await expect(page.getByText('保留到此条回答结束')).toBeVisible({ timeout: 10_000 })
    await page.getByRole('button', { name: '创建分叉' }).click()

    // 作业完成 → 自动打开新会话 → 血缘 chip 出现（标题 = 源标题（分叉））
    await expect(page.locator(LINEAGE)).toBeVisible({ timeout: 120_000 })
    await expect(page.locator(LINEAGE)).toContainText('分叉自')
    await expect(page.locator(LINEAGE)).toContainText('AITEST-SESSV2-fork-replay')

    // 新会话窗口 = 源可见历史（2 user + 2 assistant）
    await expect(page.locator('.msg--user')).toHaveCount(2, { timeout: 20_000 })
    await expect(page.locator('.msg--assistant')).toHaveCount(2)

    const job = forkJobRow(sid)
    expect(job).not.toBeNull()
    expect(job!.status).toBe('done')
    expect(job!.mode).toBe('replay')          // 种子会话无 OC 消息 → 降级
    expect(job!.newSessionId).toBeTruthy()
    // 源会话零改动
    expect(messageCount(sid)).toBe(4)
    // 工作区复制：业务文件保真 + 新 opencode.json（独立 token）
    const dstWs = job!.workspacePath
    expect(fs.readFileSync(path.join(dstWs, 'uploads', 'a.txt'), 'utf-8'))
      .toBe('attachment-内容')
    expect(fs.readFileSync(path.join(dstWs, 'code.py'), 'utf-8')).toBe('print("keep me")')
    const cfg = JSON.parse(fs.readFileSync(path.join(dstWs, 'opencode.json'), 'utf-8'))
    expect(cfg.mcp['check-manage'].url).toContain('token=')
    expect(fs.existsSync(path.join(dstWs, '.opencode'))).toBe(false)

    // 清理：删 fork 会话（连带其工作区）；源临时目录手工删
    const token = await adminToken(request)
    const del = await request.delete(`/api/ai/chat/sessions/${job!.newSessionId}`, {
      headers: { Authorization: `Bearer ${token}` },
    })
    expect([200, 207]).toContain(del.status())
    fs.rmSync(srcWs, { recursive: true, force: true })
  })

  test('TC-FORK-02 @llm：真模型回合后分叉 → native 模式 + 上下文窗口一致', async ({ page, request }, testInfo) => {
    testInfo.annotations.push({ type: 'llm' })
    test.setTimeout(420_000)
    const token = await adminToken(request)
    const create = await request.post('/api/ai/chat/sessions', {
      headers: { Authorization: `Bearer ${token}` }, data: {},
    })
    const { id } = await create.json()
    const MODEL = 'opencode/deepseek-v4.1-flash-free'
    await page.addInitScript(([sid, model]) => {
      localStorage.setItem(`check-manage:ai-chat:model:${sid}`, model!)
    }, [id, MODEL])
    // ?session=<id> 解析完成的确定性信号：该会话的 messages 请求已发出
    const msgsResp = page.waitForResponse(
      r => r.url().includes(`/sessions/${id}/messages`), { timeout: 60_000 })
    await openChatSession(page, id)
    await msgsResp
    await expect(page.locator('.composer-input textarea'))
      .toBeVisible({ timeout: 30_000 })
    await page.locator('.composer-input textarea')
      .fill('请直接回复四个字符：FORK，不要写文件、不要运行任何命令。')
    await expect(page.getByRole('button', { name: '发送' })).toBeEnabled({ timeout: 10_000 })
    await page.getByRole('button', { name: '发送' }).click()

    // 首轮收敛（助手操作条可点 = 回合结束）
    const retry = page.locator('.msg__actions--assistant [title="重新生成"]').first()
    await expect(retry).toBeVisible({ timeout: 240_000 })
    // 回合终态与后端 chat_persist 监听器释放之间有很短的收尾窗口；fork 路由在
    // listener 尚存时返回 409 SESSION_BUSY。等 running-states 不再包含本会话
    // 再点分叉，避免确定性撞上 409（前端只 toast，不会自动重试）。
    await expect.poll(async () => {
      const r = await request.get('/api/ai/chat/sessions/running-states', {
        headers: { Authorization: `Bearer ${token}` },
      })
      if (!r.ok()) return true
      const ids = (await r.json()).runningSessionIds || []
      return ids.includes(id)
    }, { timeout: 60_000, intervals: [500, 1_000] }).toBe(false)

    const forkBtn = page.locator('.msg--assistant').last().locator(FORK_BTN)
    await expect(forkBtn).toBeVisible()
    await forkBtn.click()
    await page.getByRole('button', { name: '创建分叉' }).click()

    await expect(page.locator(LINEAGE)).toBeVisible({ timeout: 180_000 })
    // 新会话窗口与源一致（1 user + 1 assistant）
    await expect(page.locator('.msg--user')).toHaveCount(1, { timeout: 20_000 })
    await expect(page.locator('.msg--assistant')).toHaveCount(1)
    // 分叉会话可继续输入（新 OC 会话已绑定新工作区）
    await expect(page.locator('.composer-input textarea')).toBeEnabled()

    const job = forkJobRow(id)
    expect(job).not.toBeNull()
    expect(job!.status).toBe('done')
    expect(job!.mode).toBe('native')          // OC 原生 fork + move 成功
    expect(messageCount(id)).toBe(2)

    // 清理两个会话（各自工作区由 delete_session 清理）
    for (const s of [job!.newSessionId, id]) {
      const del = await request.delete(`/api/ai/chat/sessions/${s}`, {
        headers: { Authorization: `Bearer ${token}` },
      })
      expect([200, 207]).toContain(del.status())
    }
  })
})
