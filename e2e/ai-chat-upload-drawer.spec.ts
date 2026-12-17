import { test, expect, type Page } from '@playwright/test'
import { writeFileSync, copyFileSync, mkdtempSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join, dirname } from 'node:path'
import { fileURLToPath } from 'node:url'

/**
 * F-upload-drawer + 文件抽屉富预览：
 *  1) 上传文件实时出现在文件抽屉的「上传文件」分组（无需发消息/刷新）。
 *  2) Markdown 文件点「预览」走 FilePreviewDialog 渲染排版（而非显示源码）。
 *  3) 图片文件点「预览」走 FilePreviewDialog 的 <img>（而非"二进制无法预览"）。
 *  4) PPTX 文件点「预览」走 @vue-office/pptx 真机渲染（逐页 slide + 文本落 DOM，
 *     而非"二进制无法预览"）。fixture 由 python-pptx 生成（两页，含 ASCII marker）。
 */

const FIXTURES_DIR = join(dirname(fileURLToPath(import.meta.url)), 'fixtures')

// dev 栈冷启动时 vite 首次按需编译 /ai-chat 路由 chunk，加上本机上传后会出现
// 一次数十秒的主线程重渲染（Vue 响应式依赖追踪，见实测 40~90s），默认 60s 用例
// 超时不够；本文件的用例统一放宽。
test.describe.configure({ timeout: 240_000 })

async function loginAndOpenChat(page: Page) {
  await page.goto('/')
  // 登录页是前端渲染：必须等 Vue 真正挂载后再 fill。页面 DOM 在挂载前就已可填，
  // 此时 fill 写入的值会被挂载首帧 patch 按初始 state 清空，点击「登录」提交的是
  // 空表单，页面停在 /login（本 spec 曾因此在 loginAndOpenChat 处超时）。
  // Vue 3 在元素 patch 时写入不可枚举的 __vnode，用它作为"v-model 已接管"的信号。
  await page.waitForFunction(() => {
    const el = document.querySelector('input[placeholder*="用户名"]')
    return !!(el as any)?.__vnode
  }, { timeout: 30_000 })
  await page.fill('input[placeholder*="用户名"]', 'admin')
  await page.fill('input[placeholder*="密码"]', 'admin123')
  await page.getByRole('button', { name: /登\s*录/ }).click()
  await page.waitForURL(/\/(home|ai-chat)/, { timeout: 40_000 })
  // 不点侧栏「AI 助手」走 in-app 路由切换：那条路径带 fade-fast transition，
  // headless Chromium 实测会卡在 opacity:0（transition 一直 running），元素虽在
  // DOM 里但 Playwright 判不可见、等 30s 超时。直接 goto 打开路由不触发 transition。
  await page.goto('/ai-chat')
  await page.getByPlaceholder(/给 AI 助手发消息/).waitFor({ state: 'visible', timeout: 90_000 })
}

async function uploadFile(page: Page, filePath: string) {
  const fileName = filePath.split(/[\\/]/).pop() || filePath
  // 上传 = file input 的 change 事件 + 异步建会话（新会话先 POST /sessions 再
  // POST files）。上传本身几秒完成，但本机随后会出现数十秒的主线程重渲染，
  // 抽屉行要等这波响应式更新落定才出现——所以等待窗口必须给足（实测 ~80s）。
  // 不用 .attach-chip 作成功信号：headless Chromium 下该 chip 的渲染更晚、不稳定。
  // 仅当行彻底不出现（change 打在被替换的旧 input 节点上而丢失）才重发一次。
  const input = () => page.locator('.composer-bar input[type="file"][multiple]')
  const row = page.locator('.ai-outputs .output-file', { hasText: fileName })
  for (let attempt = 0; attempt < 2; attempt++) {
    await input().setInputFiles(filePath)
    try {
      await row.waitFor({ state: 'attached', timeout: 90_000 })
      return
    } catch { /* change 丢失，对当前节点重发 */ }
  }
  throw new Error(`upload did not register: ${fileName}`)
}

function uploadRow(page: Page, fileName: string) {
  const drawer = page.locator('.ai-outputs')
  const group = drawer.locator('.output-group', { hasText: '上传文件' })
  return group.locator('.output-file', { hasText: fileName })
}

test('uploaded file shows up in the 上传文件 drawer group in real time', async ({ page }) => {
  const dir = mkdtempSync(join(tmpdir(), 'pw-upload-'))
  const fileName = `pw-upload-${Date.now()}.txt`
  const filePath = join(dir, fileName)
  writeFileSync(filePath, `playwright upload test ${Date.now()}`)

  await loginAndOpenChat(page)

  const drawer = page.locator('.ai-outputs')
  await expect(drawer.locator('.output-file__name', { hasText: fileName })).toHaveCount(0)

  await uploadFile(page, filePath)

  const group = drawer.locator('.output-group', { hasText: '上传文件' })
  await expect(group).toBeVisible({ timeout: 20_000 })
  await expect(group.locator('.output-file__name', { hasText: fileName })).toBeVisible({ timeout: 20_000 })

  const row = uploadRow(page, fileName)
  await expect(row.getByRole('button', { name: '预览' })).toBeVisible()
  await expect(row.locator('a.output-file__dl')).toBeVisible()

  rmSync(dir, { recursive: true, force: true })
})

test('file drawer collapses and expands all groups with one click on its title', async ({ page }) => {
  const dir = mkdtempSync(join(tmpdir(), 'pw-fold-'))
  const fileName = `pw-fold-${Date.now()}.txt`
  const filePath = join(dir, fileName)
  writeFileSync(filePath, `playwright drawer collapse test ${Date.now()}`)

  await loginAndOpenChat(page)
  await uploadFile(page, filePath)

  const drawer = page.locator('.ai-outputs')
  const group = drawer.locator('.output-group', { hasText: '上传文件' })
  await expect(group.locator('.output-file__name', { hasText: fileName })).toBeVisible({ timeout: 20_000 })

  const toggle = drawer.locator('[data-test="file-drawer-toggle"]')
  await expect(toggle).toBeVisible({ timeout: 10_000 })
  await expect(toggle).toHaveAttribute('aria-expanded', 'true')

  await toggle.click()
  await expect(toggle).toHaveAttribute('aria-expanded', 'false')
  await expect(group).toBeHidden()
  // 抽屉头部保留，可再次点击展开
  await expect(drawer).toBeVisible()
  await expect(toggle).toContainText('文件')

  await toggle.click()
  await expect(toggle).toHaveAttribute('aria-expanded', 'true')
  await expect(group.locator('.output-file__name', { hasText: fileName })).toBeVisible()

  rmSync(dir, { recursive: true, force: true })
})

test('markdown file previews as rendered HTML in the preview dialog', async ({ page }) => {
  const dir = mkdtempSync(join(tmpdir(), 'pw-md-'))
  const stamp = Date.now()
  const fileName = `pw-note-${stamp}.md`
  const heading = `预览标题${stamp}`
  writeFileSync(join(dir, fileName), `# ${heading}\n\n这是一段正文内容。\n`)

  await loginAndOpenChat(page)
  await uploadFile(page, join(dir, fileName))

  const row = uploadRow(page, fileName)
  await expect(row).toBeVisible({ timeout: 20_000 })
  await row.getByRole('button', { name: '预览' }).click()

  const dialog = page.locator('.file-preview-dialog')
  await expect(dialog).toBeVisible({ timeout: 20_000 })
  // Rendered heading (h1), not raw markdown source
  await expect(dialog.locator('h1', { hasText: heading })).toBeVisible({ timeout: 20_000 })
  await expect(dialog.locator('.fp-text')).toHaveCount(0) // not the plain-text fallback

  rmSync(dir, { recursive: true, force: true })
})

test('image file previews inline via <img> in the preview dialog', async ({ page }) => {
  const dir = mkdtempSync(join(tmpdir(), 'pw-img-'))
  const fileName = `pw-pic-${Date.now()}.png`
  // 1x1 transparent PNG
  const png = Buffer.from(
    'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==',
    'base64',
  )
  writeFileSync(join(dir, fileName), png)

  await loginAndOpenChat(page)
  await uploadFile(page, join(dir, fileName))

  const row = uploadRow(page, fileName)
  await expect(row).toBeVisible({ timeout: 20_000 })
  await row.getByRole('button', { name: '预览' }).click()

  const dialog = page.locator('.file-preview-dialog')
  await expect(dialog).toBeVisible({ timeout: 20_000 })
  const img = dialog.locator('.fp-image img')
  await expect(img).toBeVisible({ timeout: 20_000 })
  // Confirm the image actually decoded (naturalWidth > 0), not just an <img> tag
  await expect.poll(async () => img.evaluate((el) => (el as HTMLImageElement).naturalWidth), { timeout: 20_000 })
    .toBeGreaterThan(0)

  rmSync(dir, { recursive: true, force: true })
})

test('pptx file previews via the pptx renderer in the preview dialog', async ({ page }) => {
  const dir = mkdtempSync(join(tmpdir(), 'pw-pptx-'))
  const fileName = `pw-deck-${Date.now()}.pptx`
  const filePath = join(dir, fileName)
  // 固定 fixture：两页幻灯片，标题为 ASCII marker，第二页带第二个 marker——
  // 页数 + 文本双重断言，能区分「弹窗打开但只显示兜底」与「真渲染了两页」。
  copyFileSync(join(FIXTURES_DIR, 'ai-chat-pptx-preview.pptx'), filePath)

  await loginAndOpenChat(page)
  await uploadFile(page, filePath)

  const row = uploadRow(page, fileName)
  await expect(row).toBeVisible({ timeout: 20_000 })
  await row.getByRole('button', { name: '预览' }).click()

  const dialog = page.locator('.file-preview-dialog')
  await expect(dialog).toBeVisible({ timeout: 20_000 })

  // @vue-office/pptx 把每页渲染成一个 .pptx-preview-slide-wrapper。
  // 首帧要 fetch + 解析 zip、逐页建 DOM，给足超时。
  await expect(dialog.locator('.pptx-preview-slide-wrapper')).toHaveCount(2, { timeout: 30_000 })
  // 文本以 <span> 落在 DOM（非 canvas），断言两页内容都真渲染出来
  await expect(dialog.getByText('PLAYWRIGHT-PPTX-OK')).toBeVisible({ timeout: 30_000 })
  await expect(dialog.getByText('SECOND-SLIDE-MARKER')).toBeVisible()
  // 不是「二进制无法预览」的兜底态
  await expect(dialog.locator('.fp-fallback')).toHaveCount(0)

  rmSync(dir, { recursive: true, force: true })
})
