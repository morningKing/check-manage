import { test, expect, type Page } from '@playwright/test'
import http from 'node:http'
import crypto from 'node:crypto'
import { dbSeed } from './ai-full/batch/toolbox'

/**
 * 批任务完成 Webhook 真实链路（0-LLM）：
 * - 内部创建接口携带 callback_url + callback_secret；
 * - 子任务用不存在的 agent 秒级失败 → 批次进入终态；
 * - outbox 投递线程真实 POST 到本地 HTTP 服务；
 * - 校验事件头、payload 与 HMAC-SHA256 签名；响应不回显 callback_secret。
 */

test.describe.configure({ timeout: 150_000 })

async function loginAndGetAuth(page: Page): Promise<string> {
  await page.goto('/')
  await page.waitForFunction(() => {
    const el = document.querySelector('input[placeholder*="用户名"]')
    return !!(el as any)?.__vnode
  }, { timeout: 30_000 })
  await page.fill('input[placeholder*="用户名"]', 'admin')
  await page.fill('input[placeholder*="密码"]', 'admin123')
  await page.getByRole('button', { name: /登\s*录/ }).click()
  await page.waitForURL(/\/(home|ai-chat)/, { timeout: 40_000 })
  const raw = await page.evaluate(() => localStorage.getItem('check-manage:token'))
  return `Bearer ${JSON.parse(raw!)}`
}

test('batch completion actively POSTs configured webhook with HMAC signature', async ({ page }) => {
  const received: Array<{ headers: http.IncomingHttpHeaders; body: string }> = []
  const server = http.createServer((req, res) => {
    const chunks: Buffer[] = []
    req.on('data', (c) => chunks.push(c as Buffer))
    req.on('end', () => {
      received.push({
        headers: req.headers,
        body: Buffer.concat(chunks).toString('utf8'),
      })
      res.statusCode = 204
      res.end()
    })
  })
  await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve))
  const port = (server.address() as { port: number }).port
  const callbackUrl = `http://127.0.0.1:${port}/webhook/batch-done`
  const batchName = `AITEST-WEBHOOK-${Date.now()}`
  let auth = ''
  let batchId = ''

  try {
    auth = await loginAndGetAuth(page)
    const upload = await page.request.post('/api/ai/chat/batches/staging/upload', {
      headers: { Authorization: auth },
      multipart: {
        file: {
          name: 'webhook-input.txt',
          mimeType: 'text/plain',
          buffer: Buffer.from('webhook e2e input'),
        },
        upload_session_id: `u-webhook-${Date.now()}`,
      },
    })
    expect(upload.status()).toBe(201)
    const staged = await upload.json()

    const callbackSecret = crypto.randomBytes(24).toString('hex')
    const create = await page.request.post('/api/ai/chat/batches', {
      headers: { Authorization: auth },
      data: {
        name: batchName,
        prompt: 'e2e webhook',
        files: [staged],
        agent: 'e2e-no-such-agent',   // 不存在 agent → worker 认领即失败（不烧 LLM）
        callback_url: callbackUrl,
        callback_secret: callbackSecret,
      },
    })
    expect(create.status()).toBe(201)
    const detail = await create.json()
    batchId = detail.batch.id
    expect(detail.batch.callback_url).toBe(callbackUrl)
    const createText = JSON.stringify(detail)
    expect(createText).not.toContain(callbackSecret)
    expect(createText).not.toContain('callback_secret')

    // 批次无真实 LLM 也应在秒级收敛 failed → outbox 投递线程（5s 轮询）送达
    await expect.poll(() => received.length, { timeout: 45_000, intervals: [300, 500, 1000] })
      .toBeGreaterThan(0)
    const hit = received[0]
    expect(hit.headers['x-webhook-event']).toBe('ai_batch_completed')
    const ts = String(hit.headers['x-webhook-timestamp'])
    const expectedSig = crypto.createHmac('sha256', callbackSecret)
      .update(`${ts}.${hit.body}`).digest('hex')
    expect(hit.headers['x-webhook-signature']).toBe(expectedSig)

    const payload = JSON.parse(hit.body)
    expect(payload).toMatchObject({
      event: 'ai_batch_completed',
      batchId,
      status: 'failed',
      total: 1,
      done: 0,
      failed: 1,
    })

    // UI 编辑对话框：回填 callback_url；清空 URL 保存 → 后端同时清空 URL/secret
    await page.goto('/ai-chat')
    await page.getByPlaceholder(/给 AI 助手发消息/).waitFor({ state: 'visible', timeout: 60_000 })
    const reveal = page.locator('[data-test="sidebar-reveal"]')
    await reveal.waitFor({ state: 'visible', timeout: 15_000 })
    await reveal.click()
    const group = page.locator('.batch-group', { hasText: batchName }).first()
    await expect(group).toBeVisible({ timeout: 30_000 })
    await group.locator('[title="编辑 Agent/模型"]').click()
    const cbInput = page.locator('input[data-test="edit-callback-url"]')
    await expect(cbInput).toBeVisible({ timeout: 10_000 })
    await expect(cbInput).toHaveValue(callbackUrl)
    await cbInput.fill('')
    const saveResp = page.waitForResponse(
      (r) => r.url().includes('/api/ai/chat/batches/') && r.request().method() === 'PATCH',
    )
    await page.locator('.el-dialog').getByRole('button', { name: '保存' }).click()
    expect((await saveResp).status()).toBe(200)
    await expect.poll(() => {
      const rows = dbSeed(
        `SELECT callback_url, callback_secret FROM ai_chat_batches WHERE id = '${batchId}'`,
      )
      return rows[0]
    }, { timeout: 10_000 }).toEqual([null, null])
  } finally {
    if (batchId) {
      try { dbSeed(`DELETE FROM ai_delivery_outbox WHERE batch_id = '${batchId}'`) }
      catch { /* best-effort */ }
      try { dbSeed(`DELETE FROM ai_chat_batches WHERE id = '${batchId}'`) }
      catch { /* best-effort */ }
    }
    await new Promise<void>((resolve) => server.close(() => resolve()))
  }
})
