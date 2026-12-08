/**
 * 历史会话自动归档 E2E（2026-12-04）：
 * - 非置顶且闲置 > 阈值（默认 7 天）的会话收进侧栏「历史会话」系统折叠区；
 * - 置顶会话永不归档；自定义分组里的旧会话同样归档（范围=所有非置顶）；
 * - 分组计数不含历史/置顶（组头数字与组内可见行一致）；
 * - 打开历史会话 → 服务端刷新 last_active_at → 自动回到常用列表。
 *
 * 数据构造：dbSeed 直造会话（不同 last_active_at / pinned_at / group_id），
 * 不烧 LLM；标题统一 AITEST-HIST 前缀，afterAll 兜底清理。
 */
import fs from 'node:fs'
import path from 'node:path'
import { test, expect } from '@playwright/test'
import { dbSeed } from './ai-full/batch/toolbox'

const AUTH_DIR = path.join(process.cwd(), 'e2e', '.auth')
const AUTH_FILE = path.join(AUTH_DIR, 'admin.json')
const AUTH_KEYS = ['check-manage:token', 'check-manage:userInfo']

const STAMP = Date.now()
const PREFIX = `AITEST-HIST-${STAMP}`
const GID = `sg-hist-${STAMP}`
const SID = {
  recent: `sess-hr-${STAMP}`,
  old: `sess-ho-${STAMP}`,
  pinned: `sess-hp-${STAMP}`,
  grouped: `sess-hg-${STAMP}`,
}
const TITLE = {
  recent: `${PREFIX}-近期`,
  old: `${PREFIX}-旧会话`,
  pinned: `${PREFIX}-置顶旧会话`,
  grouped: `${PREFIX}-分组旧会话`,
}

test.beforeAll(async ({ browser }) => {
  fs.mkdirSync(AUTH_DIR, { recursive: true })
  let auth: Record<string, string> | null = null
  for (let attempt = 0; attempt < 3 && !auth; attempt++) {
    const ctx = await browser.newContext()
    const page = await ctx.newPage()
    try {
      await page.goto('/')
      await page.fill('input[placeholder*="用户名"]', 'admin')
      await page.fill('input[placeholder*="密码"]', 'admin123')
      await page.getByRole('button', { name: /登\s*录/ }).click()
      await page.waitForFunction(
        () => !!localStorage.getItem('check-manage:token')
           && !!localStorage.getItem('check-manage:userInfo'),
        undefined, { timeout: 30_000 })
      await page.waitForTimeout(1500)
      auth = await page.evaluate((keys) => {
        const out: Record<string, string> = {}
        for (const k of keys) {
          const v = localStorage.getItem(k)
          if (v) out[k] = v
        }
        return out
      }, AUTH_KEYS)
    } catch { /* retry */ }
    await ctx.close()
  }
  if (!auth) throw new Error('shared login failed')
  fs.writeFileSync(AUTH_FILE, JSON.stringify(auth))

  dbSeed(`
    INSERT INTO ai_chat_session_groups (id, user_id, name)
    VALUES ('${GID}', 'user-admin', '${PREFIX}-组');

    INSERT INTO ai_chat_sessions (id, user_id, title, status, last_active_at)
    VALUES ('${SID.recent}', 'user-admin', '${TITLE.recent}', 'active', NOW());

    INSERT INTO ai_chat_sessions (id, user_id, title, status, last_active_at)
    VALUES ('${SID.old}', 'user-admin', '${TITLE.old}', 'active',
            NOW() - INTERVAL '10 days');

    INSERT INTO ai_chat_sessions (id, user_id, title, status, last_active_at, pinned_at)
    VALUES ('${SID.pinned}', 'user-admin', '${TITLE.pinned}', 'active',
            NOW() - INTERVAL '10 days', NOW());

    INSERT INTO ai_chat_sessions (id, user_id, title, status, last_active_at, group_id)
    VALUES ('${SID.grouped}', 'user-admin', '${TITLE.grouped}', 'active',
            NOW() - INTERVAL '10 days', '${GID}');
  `)
})

test.afterAll(() => {
  dbSeed(`
    DELETE FROM ai_chat_sessions WHERE title LIKE '${PREFIX}%';
    DELETE FROM ai_chat_session_groups WHERE id = '${GID}';
  `)
})

test.beforeEach(async ({ context }) => {
  const auth = JSON.parse(fs.readFileSync(AUTH_FILE, 'utf-8'))
  await context.addInitScript((entries) => {
    for (const [k, v] of Object.entries(entries)) localStorage.setItem(k, v)
  }, auth)
})

async function gotoAiChat(page: import('@playwright/test').Page) {
  await page.goto('/home')
  const aiBtn = page.locator('button', { hasText: 'AI 助手' }).first()
  await aiBtn.waitFor({ state: 'visible', timeout: 30_000 })
  await aiBtn.click()
  await page.getByPlaceholder(/给 AI 助手发消息/)
    .waitFor({ state: 'visible', timeout: 30_000 })
  // 侧栏进入视图默认隐藏：点左缘展开钮
  const reveal = page.locator('[data-test="sidebar-reveal"]')
  if (await reveal.isVisible().catch(() => false)) await reveal.click()
  await page.locator('.ai-chat__sidebar').waitFor({ state: 'visible', timeout: 15_000 })
  await page.waitForTimeout(1200)
}

test('历史会话：旧会话归档、置顶豁免、重开回常用、分组计数同口径', async ({ page }) => {
  test.setTimeout(180_000)
  await gotoAiChat(page)

  // 历史区头存在（admin 有大量 >7 天会话）；默认折叠，点开
  const head = page.locator('[data-test="history-group-head"]')
  await expect(head).toBeVisible({ timeout: 20_000 })
  const body = page.locator('.history-group__body')
  if (!(await body.isVisible())) await head.click()
  await expect(body).toBeVisible({ timeout: 10_000 })

  // 旧会话（未分组）与分组旧会话都进历史区
  const oldItem = page.locator('.history-item', { hasText: TITLE.old })
  const groupedItem = page.locator('.history-item', { hasText: TITLE.grouped })
  await expect(oldItem).toHaveCount(1, { timeout: 10_000 })
  await expect(groupedItem).toHaveCount(1, { timeout: 10_000 })

  // 近期会话、置顶旧会话不进历史区；置顶旧会话在置顶区
  await expect(page.locator('.history-item', { hasText: TITLE.recent })).toHaveCount(0)
  await expect(page.locator('.history-item', { hasText: TITLE.pinned })).toHaveCount(0)
  await expect(page.locator('.pinned-item', { hasText: TITLE.pinned })).toHaveCount(1)

  // 分组计数排除历史成员：组头数字 0，组内无历史行
  const groupHead = page.locator('[data-test="custom-group-head"]',
    { hasText: `${PREFIX}-组` })
  await expect(groupHead).toHaveCount(1)
  await expect(groupHead.locator('.cgroup__count')).toHaveText('0')
  await expect(page.locator('.cgroup__item', { hasText: TITLE.grouped })).toHaveCount(0)

  // 打开历史会话 → 标记清除（服务端 last_active_at 刷新）→ 回到常用列表
  await oldItem.click()
  await expect(page.locator('.history-item', { hasText: TITLE.old }))
    .toHaveCount(0, { timeout: 15_000 })
  const normalList = page.locator(
    '.session-item:not(.history-item):not(.analysis-item):not(.cgroup__item):not(.pinned-item)')
  await expect(normalList.filter({ hasText: TITLE.old })).toHaveCount(1, { timeout: 10_000 })
})
