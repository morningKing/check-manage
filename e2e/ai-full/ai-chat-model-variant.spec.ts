/**
 * 模型推理档位（reasoning effort）E2E（2026-12-03）：
 * 真实链路 vite → Flask → OpenCode 1.19.3 → 默认模型：
 * 选档位 → 发送请求体带 variant → 回合真实成功 → 刷新后档位保留。
 */
import { test, expect } from '@playwright/test'
import { api, openChatSession, tag, waitFor } from './helpers'

test.setTimeout(420_000)

test('模型档位：选择 → 发送携带 variant → 刷新保留', async ({ page, request }) => {
  const created = await api(request, 'POST', '/ai/chat/sessions', {})
  const sid = created.json.id
  await api(request, 'PATCH', `/ai/chat/sessions/${sid}`,
    { title: tag('model-variant') })

  // 环境门：档位来自 /provider 的 model.variants。默认模型没有档位时跳过，
  // 避免把环境差异误判成功能失败（开发栈默认模型有 low/high/max）。
  const models = await api(request, 'GET', '/ai/chat/models')
  const defaultId = models.json?.default
  const defaultModel = (models.json?.models || [])
    .find((m: any) => m.id === defaultId)
  test.skip(!defaultModel?.variants?.length, '当前默认模型未声明推理档位，跳过')
  const variant = defaultModel.variants.includes('high')
    ? 'high' : defaultModel.variants[0]

  await openChatSession(page, sid)
  await page.waitForSelector('.composer-input textarea', { timeout: 30_000 })

  // ① 档位下拉出现并选择（它只在 activeId + /models 就绪后渲染，
  // 比 welcome 离场更能证明会话已打开）
  const select = page.locator('.composer-variant')
  await expect(select).toBeVisible({ timeout: 60_000 })
  await select.click()
  await page.locator('.el-select-dropdown:visible .el-select-dropdown__item')
    .filter({ hasText: new RegExp(`^${variant}$`) }).first().click()
  await expect(select).toContainText(variant)
  expect(await page.evaluate(
    (id) => localStorage.getItem(`check-manage:ai-chat:variant:${id}`), sid,
  )).toBe(variant)

  // ② 发送：拦截浏览器→后端的请求体，断言 variant 真的在链路上
  const reqP = page.waitForRequest((r) =>
    r.method() === 'POST'
    && /\/api\/ai\/chat\/sessions\/[^/]+\/messages$/.test(r.url()))
  await page.locator('.composer-input textarea')
    .fill('请直接回复两个字符：OK。不要使用任何工具。')
  await page.keyboard.press('Enter')
  const req = await reqP
  const body = req.postDataJSON()
  expect(body.variant).toBe(variant)

  // ③ 真实回合成功（OC 接受 variant 的端到端证据）
  await waitFor(async () => {
    const r = await api(request, 'GET', `/ai/chat/sessions/${sid}/messages`)
    return (r.json?.messages || []).some((m: any) => m.role === 'assistant')
      ? true : null
  }, { timeoutMs: 300_000, intervalMs: 3000 })

  // ④ 刷新后档位仍在（会话级 localStorage + hydrate）
  await page.reload()
  await expect(page.locator('.composer-variant')).toBeVisible({ timeout: 60_000 })
  await expect(page.locator('.composer-variant')).toContainText(variant)
  expect(await page.evaluate(
    (id) => localStorage.getItem(`check-manage:ai-chat:variant:${id}`), sid,
  )).toBe(variant)
})
