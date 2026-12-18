import { test, expect, type Page } from '@playwright/test'
import { dbSeed } from './ai-full/batch/toolbox'
import { newId } from './ai-full/db-helpers'

/**
 * AI 会话渲染 / SSE 连接中期优化（真实链路，DB 播种，不烧 LLM）：
 * 1) 侧栏会话列表窗口化：超过窗口只渲染前 N 条，显示更多可继续加载；
 * 2) 批任务列表 SSE 与详情 SSE 合并为一条连接（选中运行中批次不新建第二条）。
 */

const STAMP = Date.now()
const SESSION_PREFIX = `AITEST-WIN-${STAMP}`
const BATCH_NAME = `AITEST-OPT-BATCH-${STAMP}`
const BATCH_ID = newId('batch_')

async function loginAndOpenChat(page: Page) {
  await page.goto('/')
  await page.waitForFunction(() => {
    const el = document.querySelector('input[placeholder*="用户名"]')
    return !!(el as any)?.__vnode
  }, { timeout: 30_000 })
  await page.fill('input[placeholder*="用户名"]', 'admin')
  await page.fill('input[placeholder*="密码"]', 'admin123')
  await page.getByRole('button', { name: /登\s*录/ }).click()
  await page.waitForURL(/\/(home|ai-chat)/, { timeout: 40_000 })
  await page.goto('/ai-chat')
  await page.getByPlaceholder(/给 AI 助手发消息/).waitFor({ state: 'visible', timeout: 60_000 })
  const reveal = page.locator('[data-test="sidebar-reveal"]')
  if (await reveal.isVisible().catch(() => false)) await reveal.click()
  await page.locator('.ai-chat__sidebar .ai-sidebar__sessions-wrap')
    .waitFor({ state: 'visible', timeout: 30_000 })
}

test.describe.configure({ timeout: 180_000 })

test.afterAll(() => {
  dbSeed(`DELETE FROM ai_chat_sessions WHERE title LIKE '${SESSION_PREFIX}%'`)
  dbSeed(`DELETE FROM ai_chat_batches WHERE id = '${BATCH_ID}'`)
})

test('sidebar windows long session lists and loads more', async ({ page }) => {
  const values: string[] = []
  for (let i = 0; i < 70; i++) {
    const sid = `sess-win-${STAMP}-${i}`
    const title = `${SESSION_PREFIX}-${i}`
    values.push(`('${sid}', 'user-admin', '${title}', 'active', NOW())`)
  }
  dbSeed(`INSERT INTO ai_chat_sessions (id, user_id, title, status, last_active_at) VALUES ${values.join(',')}`)

  try {
    await loginAndOpenChat(page)
    const rows = page.locator(
      '.ai-chat__sidebar .session-item:not(.pinned-item):not(.history-item):not(.analysis-item):not(.cgroup__item)',
    )
    // 修复前：全部会话会话行直接挂载（当前 dev 库 800+ 行）；修复后窗口上限 60。
    await expect(rows).toHaveCount(60, { timeout: 30_000 })
    const more = page.locator('[data-test="sessions-more"]')
    await expect(more).toBeVisible({ timeout: 10_000 })
    await expect(more).toContainText('显示更多')
    await more.click()
    await expect.poll(async () => rows.count(), { timeout: 15_000 }).toBeGreaterThan(60)
  } finally {
    dbSeed(`DELETE FROM ai_chat_sessions WHERE title LIKE '${SESSION_PREFIX}%'`)
  }
})

test('batch list and selected-batch SSE share one connection', async ({ page }) => {
  dbSeed(
    `INSERT INTO ai_chat_batches (id, user_id, name, prompt, status, total, done, failed) ` +
    `VALUES ('${BATCH_ID}', 'user-admin', '${BATCH_NAME}', 'e2e', 'running', 1, 0, 0)`,
  )
  const requests: string[] = []
  page.on('request', (req) => {
    if (req.url().includes('/api/ai/chat/batches/events')) requests.push(req.url())
  })
  try {
    await loginAndOpenChat(page)
    const group = page.locator('.batch-group', { hasText: BATCH_NAME }).first()
    await expect(group).toBeVisible({ timeout: 30_000 })

    // 等 10s 列表轮询 tick 后建立批列表 SSE（非终态批次）
    await expect.poll(() => requests.length, { timeout: 25_000 }).toBe(1)

    // 展开（选中）运行中的批次：复用列表 SSE；旧实现会再开一条详情 SSE → 2 条连接
    await group.locator('.batch-group__head').click()
    await expect(group.locator('.batch-group__body')).toBeVisible({ timeout: 10_000 })
    await page.waitForTimeout(1500)
    expect(requests.length, '列表与详情应共用一条 /batches/events SSE 连接').toBe(1)
  } finally {
    dbSeed(`DELETE FROM ai_chat_batches WHERE id = '${BATCH_ID}'`)
  }
})
