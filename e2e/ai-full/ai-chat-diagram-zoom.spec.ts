/**
 * 会话图表放大（2026-12-03）：会话里的 mermaid / ```svg``` 图点击 → 全屏
 * ElImageViewer（缩放/拖拽/旋转），不再只能盯着气泡宽度里的小图。
 *
 * 真实链路、0-LLM：seedPlainSession 种一条带图表的 assistant 消息 → dev 栈
 * 页面里真实渲染（mermaid 由 md-editor 离线渲染）→ 点击/缩放/关闭。
 */
import { expect, test } from '@playwright/test'
import { openChatSession, screenshot } from './helpers'
import { seedPlainSession, cleanupSessionsByPrefix } from './db-helpers'

const MERMAID = [
  '```mermaid',
  'flowchart LR',
  '  A[开始] --> B[处理]',
  '  B --> C[结束]',
  '```',
].join('\n')

const SVG = [
  '```svg',
  '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 240 80">',
  '  <rect x="1" y="1" width="238" height="78" rx="8" fill="#eef2ff" stroke="#4c6ef5"/>',
  '  <text x="120" y="48" text-anchor="middle" font-size="20" fill="#1f2329">SVG 示意图</text>',
  '</svg>',
  '```',
].join('\n')

const VIEWER = '.el-image-viewer__wrapper'

// 冷启动（全新 browser context + vite 冷编译）首个用例实测可 >40s：
// openChatSession 只等到 chat 壳，消息/mermaid 异步渲染还要时间。
test.setTimeout(180_000)

test.describe.serial('会话图表放大', () => {
  let sid: string

  test.beforeAll(async () => {
    sid = await seedPlainSession({
      key: 'diagram-zoom',
      status: 'active',
      messages: [
        { role: 'user', text: '画两张图：mermaid 流程图 + svg' },
        { role: 'assistant', text: `流程图：\n\n${MERMAID}\n\n矢量图：\n\n${SVG}` },
      ],
    })
  })

  test.afterAll(() => { cleanupSessionsByPrefix() })

  test('TC-ZOOM-01 mermaid 图：点击放大 + 缩放 + 关闭', async ({ page }) => {
    await openChatSession(page, sid)
    const host = page.locator('.md-editor-mermaid').first()
    // 容器里除流程图外还有 md-editor 的复制/pin 图标（也是 <svg>），取第一个
    await expect(host.locator('svg').first(), 'mermaid 渲染完成').toBeVisible({ timeout: 90_000 })
    // 可点击放大的光标提示（样式在 MarkdownView scoped :deep 里）
    await expect(host).toHaveCSS('cursor', 'zoom-in')

    await host.click()
    const viewer = page.locator(VIEWER)
    await expect(viewer).toBeVisible()
    const viewerImg = page.locator('.el-image-viewer__img')
    await expect(viewerImg).toBeVisible()
    // SVG 由 mermaid DOM 序列化成 data URL；等 img 本身加载完（加载中缩放按钮无动作）
    await expect(viewerImg).toHaveAttribute('src', /^data:image\/svg\+xml;base64,/)
    await page.waitForFunction(() => {
      const el = document.querySelector('.el-image-viewer__img') as HTMLImageElement | null
      return !!el && el.complete
    })

    // actions 区第二个图标是放大（第一个是缩小）
    await page.locator('.el-image-viewer__actions__inner .el-icon').nth(1).click()
    await expect(viewerImg).toHaveAttribute('style', /scale\(1\.2\)/)
    await screenshot(page, 'diagram-zoom-mermaid')

    await page.locator('.el-image-viewer__close').click()
    await expect(viewer).toBeHidden()
  })

  test('TC-ZOOM-02 svg 图：点图放大 + 工具栏「放大查看」按钮', async ({ page }) => {
    await openChatSession(page, sid)
    const img = page.locator('img.markdown-view__svg').first()
    await expect(img, '```svg``` 渲染完成').toBeVisible({ timeout: 90_000 })

    await img.click()
    await expect(page.locator(VIEWER)).toBeVisible()
    await expect(page.locator('.el-image-viewer__img'))
      .toHaveAttribute('src', /^data:image\/svg\+xml;base64,/)
    await screenshot(page, 'diagram-zoom-svg')
    await page.locator('.el-image-viewer__close').click()
    await expect(page.locator(VIEWER)).toBeHidden()

    // 悬停工具栏上的「放大查看」按钮入口
    await page.locator('button[title="放大查看"]').first().click()
    await expect(page.locator(VIEWER)).toBeVisible()
    await page.locator('.el-image-viewer__close').click()
    await expect(page.locator(VIEWER)).toBeHidden()
  })
})
