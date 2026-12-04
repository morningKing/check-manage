/**
 * 会话自定义分组 E2E：
 *  1. 侧栏渲染：未分组 + 自定义分组（存量已惰性归入「历史会话」）+ 轨迹分析系统组；
 *  2. 新建分组 → 移动会话入组 → 组内可见/未分组消失；
 *  3. 重命名 / 删除分组（会话回未分组）。
 */
import fs from 'node:fs'
import path from 'node:path'
import { test, expect } from '@playwright/test'

const AUTH_DIR = path.join(process.cwd(), 'e2e', '.auth')
const AUTH_FILE = path.join(AUTH_DIR, 'admin.json')
const AUTH_KEYS = ['check-manage:token', 'check-manage:userInfo']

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
  const input = page.getByPlaceholder(/给 AI 助手发消息/)
  await input.waitFor({ state: 'visible', timeout: 30_000 })
  // 侧栏进入视图默认隐藏：点左缘展开钮（与 session-history-archive 同口径）
  const reveal = page.locator('[data-test="sidebar-reveal"]')
  if (await reveal.isVisible().catch(() => false)) await reveal.click()
  await page.locator('.ai-chat__sidebar').waitFor({ state: 'visible', timeout: 15_000 })
  await page.waitForTimeout(1200)
  return input
}

/** hover 显出的操作图标点击：列表会因 last_active_at 变化重排导致节点被替换、
 *  hover 丢失，单击可能永远等不到可见，这里 hover+短超时点击重试。 */
async function hoverClick(
  page: import('@playwright/test').Page,
  row: import('@playwright/test').Locator,
  icon: import('@playwright/test').Locator,
) {
  for (let i = 0; i < 6; i++) {
    await row.hover()
    try {
      await icon.click({ timeout: 2500 })
      return
    } catch { /* rerender race: re-hover and retry */ }
    await page.waitForTimeout(800)
  }
  await icon.click({ timeout: 5_000 })
}

test('会话自定义分组：新建 → 移动 → 组内渲染 → 删除回收', async ({ page }) => {
  test.setTimeout(180_000)
  const input = await gotoAiChat(page)

  // ① 结构：自定义分组头可见（存量应已惰性归入「历史会话」）+ 轨迹分析系统组
  const heads = page.locator('[data-test="custom-group-head"]')
  await heads.first().waitFor({ state: 'visible', timeout: 15_000 })
  expect(await heads.count()).toBeGreaterThanOrEqual(1)
  await expect(page.locator('[data-test="analysis-group-head"]')).toBeVisible()
  const legacy = page.locator('[data-test="custom-group-head"]', { hasText: '历史会话' }).first()
  const hasLegacy = await legacy.count()
  if (hasLegacy) await expect(legacy).toBeVisible()

  // ② 新建分组（含图标选择：选第 2 个图标 FolderOpened）。
  //    名称带时间戳，避免失败重跑时撞同名分组（同名会 409）。
  const groupName = `归档测试组${Date.now() % 100000}`
  await page.locator('[data-test="new-group-btn"]').click()
  const dialog = page.locator('[data-test="group-dialog"]')
  await dialog.waitFor({ state: 'visible', timeout: 10_000 })
  await page.locator('[data-test="group-name-input"]').fill(groupName)
  await page.locator('[data-test="group-icon-picker"] button').nth(1).click()
  await page.locator('[data-test="group-submit"]').click()
  const newHead = page.locator('[data-test="custom-group-head"]', { hasText: groupName })
  await expect(newHead).toBeVisible({ timeout: 10_000 })
  // 组头渲染所选图标（data-icon 标记）
  await expect(newHead.locator('.cgroup__icon[data-icon="FolderOpened"]')).toBeVisible()

  // ③ 移动一个未分组会话入组：新建一个会话保证未分组非空
  const input2 = page.getByPlaceholder(/给 AI 助手发消息/)
  await page.locator('button', { hasText: '新建会话' }).first().click()
  await page.waitForTimeout(2000)
  const firstUngrouped = page.locator('.session-item:not(.analysis-item):not(.cgroup__item)')
    .first()
  await firstUngrouped.waitFor({ state: 'visible', timeout: 15_000 })
  await hoverClick(page, firstUngrouped,
    firstUngrouped.locator('[data-test="session-more-btn"]'))
  // 移动菜单为下拉点选：直接点目标分组项（每行都有各自的隐藏菜单 DOM，限定可见的那个）
  await page.locator('[data-test="session-more-menu"] .el-dropdown-menu__item:visible',
    { hasText: groupName }).click()
  await page.waitForTimeout(1500)

  // ④ 组内出现 ≥1 会话（cgroup__item）
  const groupedItem = newHead.locator('..').locator('.cgroup__item')
  await expect(groupedItem.first()).toBeVisible({ timeout: 10_000 })
  void input; void input2

  // ⑤ 编辑分组：换图标（第 5 个 Timer）+ 保留名称
  await hoverClick(page, newHead, newHead.locator('[title="重命名分组"]'))
  await dialog.waitFor({ state: 'visible', timeout: 10_000 })
  await page.locator('[data-test="group-icon-picker"] button').nth(4).click()
  await page.locator('[data-test="group-submit"]').click()
  await expect(newHead.locator('.cgroup__icon[data-icon="Timer"]')).toBeVisible({ timeout: 10_000 })

  // ⑥ 删除分组 → 会话回到未分组，组头消失
  await hoverClick(page, newHead, newHead.locator('[title^="删除分组"]'))
  await page.locator('.el-message-box__btns .el-button--primary').click()
  await expect(page.locator('[data-test="custom-group-head"]',
    { hasText: groupName })).toHaveCount(0, { timeout: 10_000 })
  await page.waitForTimeout(1000)
  await expect(page.locator('.session-item:not(.analysis-item):not(.cgroup__item)')
    .first()).toBeVisible()
})
