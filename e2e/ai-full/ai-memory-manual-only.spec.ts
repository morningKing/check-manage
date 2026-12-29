/**
 * 长期记忆普通会话写入入口真链路回归（2026-12-29）：
 * - 普通交互会话的写入入口恢复：内部 /add 通道存在且受 token 保护（无 token 403）；
 * - 内置 MCP 工具清单暴露 memory_add，检索/删除保留；
 * - 批任务/扫描子会话不自动提取记忆（由后端单元测试锁定 extract_from_turn 跳过）。
 *
 * dev:all 并发启动时 Vite 先就绪、Flask/MCP 稍晚；每步先轮询就绪再断言，
 * 避免启动竞态把 500/连接失败误判为产品行为。
 */
import { test, expect } from '@playwright/test'
import type { APIRequestContext } from '@playwright/test'

const MCP_TOOLS_URL = 'http://127.0.0.1:3003/tools'

async function waitBackend(request: APIRequestContext, timeoutMs = 90_000): Promise<void> {
  const deadline = Date.now() + timeoutMs
  while (Date.now() < deadline) {
    try {
      const r = await request.post('/api/auth/login', {
        data: { username: 'admin', password: 'admin123' },
      })
      if (r.status() === 200) return
    } catch { /* backend still booting */ }
    await new Promise((res) => setTimeout(res, 1000))
  }
  throw new Error('backend not ready within 90s')
}

async function waitMcpTools(request: APIRequestContext, timeoutMs = 90_000): Promise<any[]> {
  const deadline = Date.now() + timeoutMs
  while (Date.now() < deadline) {
    try {
      const r = await request.get(MCP_TOOLS_URL)
      if (r.status() === 200) {
        const body = await r.json()
        if (Array.isArray(body)) return body
      }
    } catch { /* mcp server still booting */ }
    await new Promise((res) => setTimeout(res, 1000))
  }
  throw new Error('MCP /tools not ready within 90s')
}

test.describe('长期记忆普通会话写入入口', () => {
  test('内部 add 写入通道存在且受 token 保护（无 token 时 403 而非 404）', async ({ request }) => {
    await waitBackend(request)
    const r = await request.fetch('/api/ai/memory/internal/add', {
      method: 'POST',
      data: JSON.stringify({ userId: 'u', messages: [{ role: 'user', content: '记住X' }] }),
      headers: { 'Content-Type': 'application/json' },
    })
    expect(r.status()).toBe(403)
  })

  test('内置 MCP 记忆工具暴露 memory_add，保留 search/delete', async ({ request }) => {
    const tools = await waitMcpTools(request)
    const names = tools.map((t: any) => t.name)
    expect(names).toContain('memory_search')
    expect(names).toContain('memory_add')
    expect(names).toContain('memory_delete')
  })

  test('手动补写通道仍在（用户面/对外 API 未登录均 401）', async ({ request }) => {
    await waitBackend(request)
    // 未登录调用用户面手动补写路由：旧/新代码都应返回 401（路由存在且受鉴权保护）
    const r = await request.post('/api/ai/memories', {
      data: { text: 'manual-only probe' },
    })
    expect(r.status()).toBe(401)
    // 对外 API 同样保留（未带 API Key → 401）
    const v1 = await request.post('/api/v1/memories', { data: { text: 'x' } })
    expect(v1.status()).toBe(401)
  })
})
