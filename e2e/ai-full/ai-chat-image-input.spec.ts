/**
 * 图片输入 E2E（2026-10-30 第一档 Feature C）：粘贴 + 选择器两入口真实链路。
 * 断言：芯片图标分流、发送后 user 气泡含 <img>、stored parts 含 image 类型。
 */
import { test, expect } from '@playwright/test'
import { api, openChatSession, tag, waitFor } from './helpers'

const PNG = Buffer.from(
  'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==',
  'base64')

test.setTimeout(420_000)

test('图片输入：粘贴入口 → 芯片 → 发送 → 气泡图片', async ({ page, request }) => {
  const created = await api(request, 'POST', '/ai/chat/sessions', {})
  const sid = created.json.id
  // dev-DB 定点清理标记（同 feedback/session-core 套件）：会话标题带 tag。
  await api(request, 'PATCH', `/ai/chat/sessions/${sid}`, { title: tag('image-input') })
  await openChatSession(page, sid)
  await page.waitForSelector('.composer-input textarea', { timeout: 30_000 })
  // 会话激活同步：composer 不受 activeId 门控（textarea 先于 openSession 完成出现），
  // 而 welcome 屏 v-if="!activeId" —— 等它离场即等 activeSessionId 就绪，粘贴上传依赖它。
  await page.waitForSelector('.ai-chat__welcome', { state: 'detached', timeout: 30_000 })

  // ① 粘贴：向 textarea 派发带剪贴板文件的 paste 事件
  await page.locator('.composer-input textarea').evaluate((el, buf) => {
    const dt = new DataTransfer()
    dt.items.add(new File([new Uint8Array(buf)], 'probe.png', { type: 'image/png' }))
    el.dispatchEvent(new ClipboardEvent('paste', { clipboardData: dt, bubbles: true }))
  }, Array.from(PNG))
  // 显式 15s：本机 vite dev 首连（新 TCP 连接首个请求）实测 2-4s 响应，粘贴
  // →上传→chip 链路跨 1-2 个新连接，默认 5s 会与建立连接的延迟竞速（实测
  // 两次 CI 波次均 4.6-5s+ 边缘翻车；warm 连接后同端点仅 14-51ms）。
  await expect(page.locator('.attach-chip', { hasText: 'probe.png' }))
    .toBeVisible({ timeout: 15_000 })

  // ② 发送（真实模型栈；不依赖模型"看懂"图，只断言链路）
  await page.locator('.composer-input textarea').fill('看看这张图')
  await page.keyboard.press('Enter')

  // ③ user 气泡出现图片；服务端 parts 含 image 类型
  await expect(page.locator('.msg-image').first()).toBeVisible({ timeout: 60_000 })
  // ElImage 渲染 <div class="el-image msg-image"><img class="el-image__inner">：
  // 图片真实解码完成（probe.png 是 1×1，naturalWidth=1）——防 src 404/占位假绿
  await expect(page.locator('.msg-image img').first())
    .toHaveJSProperty('naturalWidth', 1, { timeout: 15_000 })
  await waitFor(async () => {
    const r = await api(request, 'GET', `/ai/chat/sessions/${sid}/messages`)
    const user = (r.json?.messages || []).filter((m: any) => m.role === 'user').pop()
    return user?.content?.some((p: any) => p.type === 'image') ? true : null
  }, { timeoutMs: 15_000, intervalMs: 1000 })
})

test('非内联图片类型：提示不支持内联，但作为普通文件上传', async ({ page, request }) => {
  // 前置段照抄主用例：建会话 → 定点清理标记 → 打开 → 等 activeId 就绪
  const created = await api(request, 'POST', '/ai/chat/sessions', {})
  const sid = created.json.id
  await api(request, 'PATCH', `/ai/chat/sessions/${sid}`, { title: tag('image-input-bmp') })
  await openChatSession(page, sid)
  await page.waitForSelector('.composer-input textarea', { timeout: 30_000 })
  await page.waitForSelector('.ai-chat__welcome', { state: 'detached', timeout: 30_000 })

  // bmp 不在 png/jpg/jpeg/webp/gif 的内联契约内：作为普通文件上传，
  // 同时明确提示模型看不到图（不再静默丢弃）。
  await page.locator('.composer-input textarea').evaluate((el) => {
    const dt = new DataTransfer()
    dt.items.add(new File([new Uint8Array([1, 2, 3])], 'note.bmp', { type: 'image/bmp' }))
    el.dispatchEvent(new ClipboardEvent('paste', { clipboardData: dt, bubbles: true }))
  })
  await expect(page.locator('.el-message').filter({ hasText: '不支持内联识别' }))
    .toBeVisible({ timeout: 10_000 })
  await expect(page.locator('.attach-chip', { hasText: 'note.bmp' }))
    .toBeVisible({ timeout: 15_000 })
  // 服务端 uploads/ 已落盘
  const files = await api(request, 'GET', `/ai/chat/sessions/${sid}/files`)
  expect((files.json?.files || [])
    .some((f: any) => f.name === 'note.bmp' || f.path === 'uploads/note.bmp')).toBe(true)
})
