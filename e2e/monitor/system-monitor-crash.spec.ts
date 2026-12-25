import { test, expect } from '@playwright/test'
import { spawn, type ChildProcess } from 'node:child_process'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import net from 'node:net'
import { fileURLToPath } from 'node:url'

const REPO_ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../..')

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
  try {
    proc.kill()
  } catch {}
  if (await waitChildExit(proc, 5000)) return
  try {
    proc.kill('SIGKILL')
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
        console.warn(`[monitor-crash-e2e] cleanup skipped: ${(err as Error).message}`)
        return
      }
      await new Promise(r => setTimeout(r, 200 * (attempt + 1)))
    }
  }
}

test('崩溃诊断：后端进程消失后归类根因并展示日志/指标证据', async ({ page }) => {
  test.setTimeout(90_000)
  const port = await freePort()
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'monitor-crash-'))
  const serverDir = path.join(root, 'server')
  fs.mkdirSync(serverDir, { recursive: true })
  fs.writeFileSync(path.join(serverDir, '.env'),
    'BACKEND_WATCHDOG_INTERVAL_SEC=3\nOPENAPI_SPLIT=0\n', 'utf8')
  fs.writeFileSync(path.join(serverDir, 'ai-chat.log'), 'INFO start\n', 'utf8')
  fs.writeFileSync(path.join(serverDir, 'proxy.log'), 'proxy boot ok\n', 'utf8')
  fs.writeFileSync(path.join(serverDir, 'proxy-backend.log'),
    'INFO start\nTraceback (most recent call last):\n  File "app.py", line 1, in <module>\nRuntimeError: boom crash\n',
    'utf8')
  const pidFile = path.join(root, 'harness-target.pid')
  fs.writeFileSync(pidFile, String(process.pid), 'utf8')
  const token = `E2E-TOKEN-${'x'.repeat(24)}`
  let output = ''
  let spawnError: Error | null = null
  const proc = spawn('python', ['e2e/monitor/autoheal_harness.py'], {
    cwd: REPO_ROOT,
    env: {
      ...process.env,
      MONITOR_HOST: '127.0.0.1',
      MONITOR_PORT: String(port),
      MONITOR_TOKEN: token,
      MONITOR_DB_PATH: path.join(root, 'monitor.db'),
      MONITOR_DEPLOY_ROOT: root,
      MONITOR_ENV_FILE: path.join(root, 'monitor.env'),
      MONITOR_STACK_ENV_FILE: path.join(serverDir, '.env'),
      AUTOHEAL_ENABLED: '0',
      DEPLOY_ENABLED: '1',
      MONITOR_SAMPLE_INTERVAL_SEC: '1',
      MONITOR_PERSIST_INTERVAL_SEC: '5',
      MONITOR_DB_SAMPLE_INTERVAL_SEC: '5',
      HARNESS_TARGET_ROLE: 'backend',
      PROXY_PORT: '19999',
      BACKEND_URL: 'http://127.0.0.1:19998',
      MCP_HEALTH_URL: 'http://127.0.0.1:19997/health',
      OPENCODE_BASE_URL: 'http://127.0.0.1:19996',
      DB_HOST: '127.0.0.1',
      DB_PORT: '19995',
      AI_CHAT_LOG_FILE: path.join(serverDir, 'ai-chat.log'),
    },
    stdio: ['ignore', 'pipe', 'pipe'],
  })
  const capture = (chunk: Buffer) => { output = (output + chunk.toString()).slice(-8000) }
  proc.stdout?.on('data', capture)
  proc.stderr?.on('data', capture)
  proc.on('error', err => { spawnError = err })
  const diagnostics = () => {
    const parts: string[] = []
    if (spawnError) parts.push(`spawn error: ${spawnError.message}`)
    if (proc.exitCode !== null) parts.push(`exit code: ${proc.exitCode}`)
    if (output.trim()) parts.push(`output:\n${output.trim()}`)
    return parts.join('\n')
  }
  const startupFailure = () => {
    if (spawnError) return `spawn error: ${spawnError.message}`
    if (proc.exitCode !== null || proc.signalCode !== null) {
      return `exited before ready (code=${proc.exitCode})${output ? `\n${output}` : ''}`
    }
    return ''
  }
  const base = `http://127.0.0.1:${port}`
  try {
    await waitHealth(base, startupFailure)
    await page.goto(base)
    await page.locator('[data-test="token-input"]').fill(token)
    await page.locator('[data-test="token-submit"]').click()
    await expect(page.locator('[data-test="overview"]')).toBeVisible()
    await expect(page.locator('[data-test="proc-row-backend"]')).toContainText('running', { timeout: 15_000 })
    await expect(page.locator('[data-test="crash-panel"]')).toContainText('暂无进程崩溃记录')

    // 让目标角色从 running 变成 missing → 监控记录一次崩溃事件
    fs.rmSync(pidFile, { force: true })
    const crashItem = page.locator('[data-test="crash-item"]').first()
    await expect(crashItem).toBeVisible({ timeout: 25_000 })
    await expect(crashItem).toHaveAttribute('data-role', 'backend')
    await expect(crashItem).toHaveAttribute('data-category', 'python_exception')
    await expect(crashItem.locator('[data-test="crash-item-summary"]'))
      .toContainText('RuntimeError: boom crash')
    await expect(page.locator('[data-test="crash-summary"]')).toContainText('最近 1 次崩溃')

    await crashItem.locator('summary').click()
    await expect(crashItem).toContainText('异常堆栈')
    await expect(crashItem).toContainText('崩溃前指标')
    await expect(crashItem).toContainText('monitor-transition')
    await crashItem.locator('[data-test="crash-open-log"]').click()
    await expect(page.locator('[data-test="log-viewer"]')).toBeVisible()
    await expect(page.locator('[data-test="log-pane"]')).toContainText('RuntimeError: boom crash')
    await expect(page.locator('[data-test="file-proxy"]')).toBeVisible()
  } catch (err) {
    const diag = diagnostics()
    if (diag) console.error(`[monitor-crash-e2e] diagnostics:\n${diag}`)
    throw err
  } finally {
    await stopChild(proc)
    await removeDirWithRetry(root)
  }
})
