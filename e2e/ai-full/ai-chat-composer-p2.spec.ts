/**
 * 输入区 P2 三件套 E2E（2026-12-03）：
 * 1) 会话草稿：刷新恢复 + 会话隔离；
 * 2) 普通文件拖拽上传（不再只收图片）；
 * 3) 运行中排队插话：撤回 + 编辑回填。
 */
import { test, expect } from '@playwright/test'
import { api, openChatSession, tag, waitFor } from './helpers'

test.setTimeout(420_000)

test('草稿：刷新恢复 + 会话隔离', async ({ page, request }) => {
  const a = await api(request, 'POST', '/ai/chat/sessions', {})
  const b = await api(request, 'POST', '/ai/chat/sessions', {})
  const sidA = a.json.id
  const sidB = b.json.id
  await api(request, 'PATCH', `/ai/chat/sessions/${sidA}`, { title: tag('draft-a') })
  await api(request, 'PATCH', `/ai/chat/sessions/${sidB}`, { title: tag('draft-b') })

  const draft = `草稿A-${Date.now()}`
  await openChatSession(page, sidA)
  await page.waitForSelector('.composer-input textarea', { timeout: 30_000 })
  await page.waitForSelector('.ai-chat__welcome', { state: 'detached', timeout: 60_000 })
  await page.locator('.composer-input textarea').fill(draft)
  await page.waitForTimeout(600)   // 300ms 防抖落盘

  // 刷新后恢复（草稿按会话 localStorage 持久化）
  await page.reload()
  await expect(page.locator('.composer-input textarea')).toHaveValue(draft,
    { timeout: 60_000 })

  // 切到另一个会话：不串草稿
  await page.goto(`/ai-chat?session=${sidB}`)
  await expect(page.locator('.composer-input textarea')).toHaveValue('',
    { timeout: 60_000 })

  // 切回 A：草稿还在
  await page.goto(`/ai-chat?session=${sidA}`)
  await expect(page.locator('.composer-input textarea')).toHaveValue(draft,
    { timeout: 60_000 })
})

test('普通文件：拖拽上传为附件并落盘 uploads/', async ({ page, request }) => {
  const created = await api(request, 'POST', '/ai/chat/sessions', {})
  const sid = created.json.id
  await api(request, 'PATCH', `/ai/chat/sessions/${sid}`, { title: tag('drop-file') })

  await openChatSession(page, sid)
  await page.waitForSelector('.composer-input textarea', { timeout: 30_000 })
  await page.waitForSelector('.ai-chat__welcome', { state: 'detached', timeout: 60_000 })

  const body = `P2 drop probe ${Date.now()}`
  await page.locator('.composer-card').first().evaluate((el, text) => {
    const dt = new DataTransfer()
    dt.items.add(new File([text], 'note.txt', { type: 'text/plain' }))
    el.dispatchEvent(new DragEvent('drop', {
      dataTransfer: dt, bubbles: true, cancelable: true,
    }))
  }, body)

  await expect(page.locator('.attach-chip', { hasText: 'note.txt' }))
    .toBeVisible({ timeout: 15_000 })
  await waitFor(async () => {
    const r = await api(request, 'GET', `/ai/chat/sessions/${sid}/files`)
    return (r.json?.files || [])
      .some((f: any) => f.name === 'note.txt' || f.path === 'uploads/note.txt')
      ? true : null
  }, { timeoutMs: 15_000, intervalMs: 1000 })
})

test('排队插话：撤回 + 编辑回填', async ({ page, request }) => {
  const created = await api(request, 'POST', '/ai/chat/sessions', {})
  const sid = created.json.id
  await api(request, 'PATCH', `/ai/chat/sessions/${sid}`, { title: tag('queue-edit') })

  // 尽量拉长首轮时长，给排队/撤回操作留窗口（默认模型有档位时用最高档）。
  const models = await api(request, 'GET', '/ai/chat/models')
  const defModel = (models.json?.models || [])
    .find((m: any) => m.id === models.json?.default)
  const variant = defModel?.variants?.includes('max')
    ? 'max' : (defModel?.variants || []).slice(-1)[0]
  if (variant) {
    await page.addInitScript(({ id, v }) => {
      localStorage.setItem(`check-manage:ai-chat:variant:${id}`, v)
    }, { id: sid, v: variant })
  }

  await openChatSession(page, sid)
  await page.waitForSelector('.composer-input textarea', { timeout: 30_000 })
  await page.waitForSelector('.ai-chat__welcome', { state: 'detached', timeout: 60_000 })

  // 长回答，保持 streaming 窗口
  await page.locator('.composer-input textarea').fill(
    '请写一篇 800 字的中文散文，主题：春天。不要使用任何工具，直接输出正文。')
  await page.keyboard.press('Enter')
  await expect(page.locator('.composer-send--stop')).toBeVisible({ timeout: 30_000 })

  const q1 = `排队撤回-${Date.now()}`
  await page.locator('.composer-input textarea').fill(q1)
  await page.keyboard.press('Enter')
  const queued1 = page.locator('.msg')
    .filter({ has: page.locator('.msg__queued-tag') })
    .filter({ hasText: q1 })
  await expect(queued1).toBeVisible({ timeout: 15_000 })
  await queued1.locator('[data-test="cancel-queued"]').click()
  await expect(queued1).toHaveCount(0)

  const q2 = `排队编辑-${Date.now()}`
  await page.locator('.composer-input textarea').fill(q2)
  await page.keyboard.press('Enter')
  const queued2 = page.locator('.msg')
    .filter({ has: page.locator('.msg__queued-tag') })
    .filter({ hasText: q2 })
  await expect(queued2).toBeVisible({ timeout: 15_000 })
  await queued2.locator('[data-test="edit-msg"]').click()
  await expect(queued2).toHaveCount(0)
  await expect(page.locator('.composer-input textarea')).toHaveValue(q2)
  // 清空，避免编辑内容被误发
  await page.locator('.composer-input textarea').fill('')

  // 首轮结束后：撤回/编辑的两条消息都不应落库
  await waitFor(async () => {
    const r = await api(request, 'GET', `/ai/chat/sessions/${sid}/messages`)
    const msgs = r.json?.messages || []
    const leaked = msgs.some((m: any) => m.role === 'user'
      && JSON.stringify(m.content).includes(q1))
      || msgs.some((m: any) => m.role === 'user'
        && JSON.stringify(m.content).includes(q2))
    if (leaked) throw new Error('撤回/编辑的排队消息不应发送给后端')
    return msgs.some((m: any) => m.role === 'assistant') ? true : null
  }, { timeoutMs: 300_000, intervalMs: 3000 })
})

test('切页签期间回合结束：排队消息保留并自动补发', async ({ page, request }) => {
  const created = await api(request, 'POST', '/ai/chat/sessions', {})
  const sid = created.json.id
  await api(request, 'PATCH', `/ai/chat/sessions/${sid}`, { title: tag('queue-tab') })

  // 拉长首轮，给排队+切页签操作留窗口
  const models = await api(request, 'GET', '/ai/chat/models')
  const defModel = (models.json?.models || [])
    .find((m: any) => m.id === models.json?.default)
  const variant = defModel?.variants?.includes('max')
    ? 'max' : (defModel?.variants || []).slice(-1)[0]
  if (variant) {
    await page.addInitScript(({ id, v }) => {
      localStorage.setItem(`check-manage:ai-chat:variant:${id}`, v)
    }, { id: sid, v: variant })
  }

  await openChatSession(page, sid)
  const composer = page.locator('.composer-input textarea')
  await composer.waitFor({ state: 'visible', timeout: 30_000 })
  await page.waitForSelector('.ai-chat__welcome', { state: 'detached', timeout: 60_000 })
  // activeId 从 null → sid 时草稿 watcher 会把输入框刷成 readDraft(sid)；
  // 等这次重置落定再输入，避免刚 fill 的文本被随即清空（Enter 成空操作）。
  await page.waitForTimeout(1000)

  await composer.fill(
    '请写一篇 800 字的中文散文，主题：春天。不要使用任何工具，直接输出正文。')
  await expect(composer).toHaveValue(/春天/)
  await page.keyboard.press('Enter')
  await expect(page.locator('.composer-send--stop')).toBeVisible({ timeout: 30_000 })

  const q = `排队切页签-${Date.now()}`
  await composer.fill(q)
  await expect(composer).toHaveValue(q)
  await page.keyboard.press('Enter')
  const queued = page.locator('.msg')
    .filter({ has: page.locator('.msg__queued-tag') })
    .filter({ hasText: q })
  await expect(queued).toBeVisible({ timeout: 15_000 })

  // 记录 AI 页签标题（此时页签栏：首页 + AI 助手）
  const aiTab = page.locator('.tab-item').filter({ hasNotText: '首页' }).last()
  await expect(aiTab).toBeVisible({ timeout: 15_000 })
  const aiTabName = (await aiTab.locator('.tab-name').innerText()).trim()

  // 点其他页签（首页）：AI 页被 keep-alive 失活 → SSE suspend
  await page.locator('.tab-item').filter({ hasText: '首页' }).first().click()
  await expect(page).toHaveURL(/\/home/, { timeout: 15_000 })

  // 离开期间首轮在服务端真正收敛（idle + 助手消息已落库；SSE 关闭期间
  // session.idle 事件错过，只能靠切回后的 runtime-state 对账发现）
  await waitFor(async () => {
    const st = await api(request, 'GET', `/ai/chat/sessions/${sid}/runtime-state`)
    if (st.json?.turnStatus !== 'idle') return null
    const r = await api(request, 'GET', `/ai/chat/sessions/${sid}/messages`)
    const msgs = r.json?.messages || []
    return msgs.some((m: any) => m.role === 'assistant') ? true : null
  }, { timeoutMs: 300_000, intervalMs: 1000 })

  // 切回 AI 页签：重连对账发现 idle → 保留排队气泡并补发
  await page.locator('.tab-item').filter({ hasText: aiTabName }).first().click()
  await expect(page).toHaveURL(/\/ai-chat/, { timeout: 15_000 })

  // 补发成功：排队消息落库为正式 user 消息
  await waitFor(async () => {
    const r = await api(request, 'GET', `/ai/chat/sessions/${sid}/messages`)
    const msgs = r.json?.messages || []
    return msgs.some((m: any) => m.role === 'user'
      && JSON.stringify(m.content).includes(q)) ? true : null
  }, { timeoutMs: 60_000, intervalMs: 1000 })

  // UI：排队标记消失，消息以正式气泡可见
  await expect(page.locator('.msg').filter({ hasText: q }).first())
    .toBeVisible({ timeout: 15_000 })
  await expect(page.locator('.msg')
    .filter({ has: page.locator('.msg__queued-tag') })
    .filter({ hasText: q })).toHaveCount(0)

  // 清理：中止补发触发的第二回合，避免继续占模型
  await api(request, 'POST', `/ai/chat/sessions/${sid}/abort`, {})
})
