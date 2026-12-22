import { test, expect } from '@playwright/test'
import { spawn } from 'node:child_process'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import net from 'node:net'
import { fileURLToPath } from 'node:url'

function freePort(): Promise<number> {
  return new Promise((resolve, reject) => {
    const s = net.createServer()
    s.listen(0, '127.0.0.1', () => {
      const addr = s.address()
      const port = typeof addr === 'object' && addr ? addr.port : 0
      s.close(() => resolve(port))
    })
    s.on('error', reject)
  })
}

async function waitHealth(base: string) {
  for (let i = 0; i < 100; i += 1) {
    try {
      const r = await fetch(`${base}/api/healthz`)
      if (r.ok) return
    } catch {}
    await new Promise(r => setTimeout(r, 100))
  }
  throw new Error('monitor not ready')
}

test('监控总览 + 日志跟尾 + token 保护真实链路', async ({ page }) => {
  test.setTimeout(120_000)
  const port = await freePort()
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'monitor-e2e-'))
  const serverDir = path.join(root, 'server')
  fs.mkdirSync(serverDir, { recursive: true })
  const chatLog = path.join(serverDir, 'ai-chat.log')
  const serveLog = path.join(serverDir, 'oc-serve.log')
  fs.writeFileSync(chatLog, 'INFO start\n', 'utf8')
  fs.writeFileSync(serveLog, 'serve ready\n', 'utf8')
  const dbPath = path.join(root, 'monitor.db')
  const token = 'E2E-TOKEN-' + 'x'.repeat(24)
  const proc = spawn('python', ['-m', 'monitor.server'], {
    cwd: path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../..'),
    env: {
      ...process.env,
      MONITOR_HOST: '127.0.0.1',
      MONITOR_PORT: String(port),
      MONITOR_TOKEN: token,
      MONITOR_DB_PATH: dbPath,
      MONITOR_DEPLOY_ROOT: root,
      MONITOR_STACK_ENV_FILE: path.join(serverDir, '.env'),
      PROXY_PORT: '19999',
      BACKEND_URL: 'http://127.0.0.1:19998',
      MCP_HEALTH_URL: 'http://127.0.0.1:19997/health',
      OPENCODE_BASE_URL: 'http://127.0.0.1:19996',
      DB_HOST: '127.0.0.1',
      DB_PORT: '19995',
      AI_CHAT_LOG_FILE: chatLog,
    },
    stdio: 'ignore',
  })
  const base = `http://127.0.0.1:${port}`
  try {
    await waitHealth(base)
    await page.goto(base)
    await expect(page.locator('[data-test="token-form"]')).toBeVisible()
    await page.locator('[data-test="token-input"]').fill('wrong-token')
    await page.locator('[data-test="token-submit"]').click()
    await expect(page.locator('#login-error')).toContainText('失败')
    await page.locator('[data-test="token-input"]').fill(token)
    await page.locator('[data-test="token-submit"]').click()
    await expect(page.locator('[data-test="overview"]')).toBeVisible()
    await expect(page.locator('[data-test="kpi-cpu"]')).not.toHaveText('—')

    // 日志页跟尾/暂停/筛选/切文件
    await page.locator('[data-test="tab-logs"]').click()
    await expect(page.locator('[data-test="log-pane"]')).toBeVisible()
    await expect(page.locator('[data-test="file-chat"]')).toBeVisible()
    await expect(page.locator('[data-test="file-serve"]')).toBeVisible()
    const marker = `MONITOR-E2E-LINE-${Date.now()}`
    fs.appendFileSync(chatLog, `\n${marker}\n`, 'utf8')
    await expect(page.locator('[data-test="log-pane"]')).toContainText(marker, { timeout: 10_000 })
    await page.locator('[data-test="pause-btn"]').click()
    const marker2 = `MONITOR-E2E-PAUSE-${Date.now()}`
    fs.appendFileSync(chatLog, `\n${marker2}\n`, 'utf8')
    await page.waitForTimeout(3500)
    await expect(page.locator('[data-test="log-pane"]')).not.toContainText(marker2)
    await page.locator('[data-test="pause-btn"]').click()
    await expect(page.locator('[data-test="log-pane"]')).toContainText(marker2, { timeout: 10_000 })
    await page.locator('[data-test="filter-input"]').fill(marker)
    await expect(page.locator('.log-viewer__status')).toContainText('命中 1 /')
    await page.locator('[data-test="filter-input"]').fill('')
    await page.locator('[data-test="file-serve"]').click()
    await expect(page.locator('[data-test="log-pane"]')).toContainText('serve ready')
    await expect(page.locator('[data-test="log-pane"]')).not.toContainText(marker)
  } finally {
    proc.kill()
    fs.rmSync(root, { recursive: true, force: true })
  }
})
