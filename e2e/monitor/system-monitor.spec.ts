import { test, expect } from '@playwright/test'
import { spawn, spawnSync, type ChildProcess } from 'node:child_process'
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

async function waitHealth(base: string, getFailure: () => string) {
  for (let i = 0; i < 150; i += 1) {
    const failure = getFailure()
    if (failure) throw new Error(`monitor failed to start: ${failure}`)
    try {
      const r = await fetch(`${base}/api/healthz`)
      if (r.ok) return
    } catch {}
    await new Promise(r => setTimeout(r, 100))
  }
  throw new Error(`monitor not ready${getFailure() ? `\n${getFailure()}` : ''}`)
}

function waitChildExit(proc: ChildProcess, timeoutMs: number): Promise<boolean> {
  if (proc.exitCode !== null || proc.signalCode !== null) return Promise.resolve(true)
  return new Promise(resolve => {
    let settled = false
    const finish = (exited: boolean) => {
      if (settled) return
      settled = true
      clearTimeout(timer)
      proc.removeListener('exit', onExit)
      proc.removeListener('close', onClose)
      resolve(exited)
    }
    const onExit = () => finish(true)
    const onClose = () => finish(true)
    const timer = setTimeout(() => finish(false), timeoutMs)
    proc.once('exit', onExit)
    proc.once('close', onClose)
  })
}

async function stopChild(proc: ChildProcess) {
  if (proc.exitCode !== null || proc.signalCode !== null) return
  if (!proc.pid) return
  try {
    proc.kill()
  } catch {}
  if (await waitChildExit(proc, 5000)) return
  // 优雅退出超时：强杀进程树后再等待句柄释放，避免 Windows 清理目录时 EPERM/EBUSY
  try {
    if (process.platform === 'win32') {
      spawnSync('taskkill', ['/pid', String(proc.pid), '/T', '/F'], { stdio: 'ignore' })
    } else {
      try {
        proc.kill('SIGKILL')
      } catch {}
    }
  } catch {}
  await waitChildExit(proc, 3000)
}

async function removeDirWithRetry(dir: string) {
  for (let attempt = 0; attempt < 6; attempt += 1) {
    try {
      fs.rmSync(dir, { recursive: true, force: true, maxRetries: 5, retryDelay: 200 })
      return
    } catch (err) {
      if (attempt === 5) {
        // 清理失败不应掩盖测试结论；临时目录残留仅告警
        console.warn(`[monitor-e2e] cleanup skipped: ${(err as Error).message}`)
        return
      }
      await new Promise(r => setTimeout(r, 200 * (attempt + 1)))
    }
  }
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
  let output = ''
  let spawnError: Error | null = null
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
      AUTOHEAL_ENABLED: '0',
      MONITOR_SAMPLE_INTERVAL_SEC: '1',
      MONITOR_PERSIST_INTERVAL_SEC: '1',
      MONITOR_DB_SAMPLE_INTERVAL_SEC: '1',
      PROXY_PORT: '19999',
      BACKEND_URL: 'http://127.0.0.1:19998',
      MCP_HEALTH_URL: 'http://127.0.0.1:19997/health',
      OPENCODE_BASE_URL: 'http://127.0.0.1:19996',
      DB_HOST: '127.0.0.1',
      DB_PORT: '19995',
      AI_CHAT_LOG_FILE: chatLog,
    },
    stdio: ['ignore', 'pipe', 'pipe'],
  })
  const capture = (chunk: Buffer) => {
    output = (output + chunk.toString()).slice(-8000)
  }
  proc.stdout?.on('data', capture)
  proc.stderr?.on('data', capture)
  proc.on('error', err => {
    spawnError = err
  })
  const diagnostics = () => {
    const parts: string[] = []
    if (spawnError) parts.push(`spawn error: ${spawnError.message}`)
    if (proc.exitCode !== null) parts.push(`exit code: ${proc.exitCode}`)
    if (proc.signalCode) parts.push(`signal: ${proc.signalCode}`)
    if (output.trim()) parts.push(`output:\n${output.trim()}`)
    return parts.join('\n')
  }
  const startupFailure = () => {
    if (spawnError) return `spawn error: ${spawnError.message}${output.trim() ? `\n${output.trim()}` : ''}`
    if (proc.exitCode !== null || proc.signalCode !== null) {
      return `exited before ready (code=${proc.exitCode}, signal=${proc.signalCode})${output.trim() ? `\n${output.trim()}` : ''}`
    }
    return ''
  }
  const base = `http://127.0.0.1:${port}`
  try {
    await waitHealth(base, startupFailure)
    await page.goto(base)
    await expect(page.locator('[data-test="token-form"]')).toBeVisible()
    await page.locator('[data-test="token-input"]').fill('wrong-token')
    await page.locator('[data-test="token-submit"]').click()
    await expect(page.locator('#login-error')).toContainText('失败')
    await page.locator('[data-test="token-input"]').fill(token)
    await page.locator('[data-test="token-submit"]').click()
    await expect(page.locator('[data-test="overview"]')).toBeVisible()
    await expect(page.locator('[data-test="kpi-cpu"]')).not.toHaveText('—', { timeout: 15_000 })

    // 降级总览：不可达端口 → 严重状态、服务矩阵 down、告警/事件、采集错误
    await expect(page.locator('[data-test="status-badge"]')).toContainText('严重', { timeout: 15_000 })
    await expect(page.locator('[data-test="service-proxy"]')).toContainText('down', { timeout: 15_000 })
    await expect(page.locator('[data-test="service-backend"]')).toContainText('down')
    await expect(page.locator('[data-test="service-proxy"]')).toContainText('19999')
    await expect(page.locator('[data-test="alerts-list"]')).toContainText('不可用', { timeout: 15_000 })
    await expect(page.locator('[data-test="alert-events"] [data-test="alert-event-item"]').first())
      .toContainText('触发', { timeout: 15_000 })
    await expect(page.locator('[data-test="collector-errors"]')).toContainText('database', { timeout: 15_000 })
    await expect(page.locator('[data-test="overview-meta"]')).toContainText('采样 1s')
    await expect(page.locator('[data-test="process-table"] tr.missing').first()).toBeVisible({ timeout: 15_000 })

    // 趋势图：范围切换触发 /api/history 并渲染曲线，指标切换请求对应 metric
    await page.waitForTimeout(1200)
    const rangeRequest = page.waitForRequest(r => r.url().includes('/api/history') && r.url().includes('range=1h'))
    await page.locator('[data-test="history-range"]').selectOption('1h')
    await rangeRequest
    await expect(page.locator('[data-test="history-chart"] svg')).toBeVisible({ timeout: 10_000 })
    await expect(page.locator('[data-test="history-stats"]')).toContainText('最新点')
    await expect(page.locator('[data-test="history-stats"]')).toContainText('当前')
    const metricRequest = page.waitForRequest(r => r.url().includes('/api/history')
      && r.url().includes(encodeURIComponent('host.mem_available_pct')))
    await page.locator('[data-test="history-metric"]').selectOption('host.mem_available_pct')
    await metricRequest
    await expect(page.locator('[data-test="history-stats"]')).toContainText('host.mem_available_pct')

    // 最近异常日志可点击跳到日志页并预填筛选
    const errorMarker = `ERROR E2E-CLICK-${Date.now()}`
    fs.appendFileSync(chatLog, `${errorMarker}
`, 'utf8')
    const errItem = page.locator('[data-test="recent-error-item"]').filter({ hasText: errorMarker })
    await expect(errItem).toBeVisible({ timeout: 15_000 })
    await errItem.click()
    await expect(page.locator('[data-test="log-viewer"]')).toBeVisible()
    await expect(page.locator('[data-test="filter-input"]')).toHaveValue(errorMarker)
    await expect(page.locator('[data-test="log-pane"]')).toContainText(errorMarker, { timeout: 10_000 })
    await page.locator('[data-test="filter-input"]').fill('')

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

    // 当前日志文件被删除后显示“等待文件”状态
    fs.rmSync(serveLog, { force: true })
    await expect(page.locator('#log-status')).toContainText('等待文件', { timeout: 10_000 })
  } catch (err) {
    const diag = diagnostics()
    if (diag) console.error(`[monitor-e2e] diagnostics:\n${diag}`)
    throw err
  } finally {
    await stopChild(proc)
    await removeDirWithRetry(root)
  }
})
