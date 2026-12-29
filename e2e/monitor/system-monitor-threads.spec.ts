import { test, expect } from '@playwright/test'
import { spawn, spawnSync, type ChildProcess } from 'node:child_process'
import http from 'node:http'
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
  if (!proc.pid) return
  try { proc.kill() } catch {}
  if (await waitChildExit(proc, 5000)) return
  try {
    if (process.platform === 'win32') {
      spawnSync('taskkill', ['/pid', String(proc.pid), '/T', '/F'], { stdio: 'ignore' })
    } else {
      try { proc.kill('SIGKILL') } catch {}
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
        console.warn(`[monitor-threads-e2e] cleanup skipped: ${(err as Error).message}`)
        return
      }
      await new Promise(r => setTimeout(r, 200 * (attempt + 1)))
    }
  }
}

function threadRecord(ident: number, name: string, hash: string, waitKind: string, file: string,
  func: string, extraFrames: Array<{ file: string; line: number; function: string }> = []) {
  const line = 2300
  const frames = [{ file, line, function: func }, ...extraFrames]
  return {
    ident, nativeId: ident + 100, name, daemon: true,
    prefix: name.split('-')[0] || 'other', isCaptureThread: false,
    waitKind, top: frames[0], frames, frameCount: frames.length, stackHash: hash,
  }
}

function startStub(port: number) {
  const backendSnapshot = () => ({
    ts: Date.now(), process: 'backend', pid: 111, threadsTotal: 3, truncated: false,
    byPrefix: { waitress: 2, pool: 1 }, waitKinds: { other: 1, idle: 1, lock_wait: 1 },
    capturedMs: 1.0,
    threads: [
      threadRecord(101, 'waitress-1', 'hash-w1', 'other', 'server/routes/ai_chat.py', 'sse_events',
        [{ file: 'server/utils/db.py', line: 60, function: 'query' }]),
      threadRecord(102, 'waitress-2', 'hash-w2', 'idle', 'waitress/task.py', 'handler_thread'),
      threadRecord(103, 'pool-1', 'hash-p1', 'lock_wait', 'server/utils/batch_engine.py', 'claim', []),
    ],
  })
  const proxySnapshot = () => ({
    ts: Date.now(), process: 'proxy', pid: 222, threadsTotal: 2, truncated: false,
    byPrefix: { Thread: 2 }, waitKinds: { lock_wait: 1, idle: 1 }, capturedMs: 1.0,
    threads: [
      threadRecord(201, 'Thread-1', 'hash-t1', 'lock_wait', 'server/utils/opencode_event_hub.py', 'subscribe_events'),
      threadRecord(202, 'Thread-2', 'hash-t2', 'idle', 'http/server.py', 'handle_one_request'),
    ],
  })
  const server = http.createServer((req, res) => {
    const url = (req.url || '').split('?')[0]
    const send = (status: number, data: unknown) => {
      const body = JSON.stringify(data)
      res.writeHead(status, { 'Content-Type': 'application/json', 'Content-Length': Buffer.byteLength(body) })
      res.end(body)
    }
    if (url === '/metrics/runtime') {
      return send(200, {
        ts: Math.floor(Date.now() / 1000),
        threads: { total: 12, byPrefix: { waitress: 3 } },
        sse: { active: 0, max: 48 }, opencodeHubs: 0, listeners: 0,
      })
    }
    if (url === '/metrics/threads') return send(200, backendSnapshot())
    if (url === '/__monitor/threads') return send(200, proxySnapshot())
    if (url === '/ai/chat/sessions/running-states' || url === '/api/ai/chat/sessions/running-states') {
      return send(401, { error: 'unauthorized' })
    }
    if (url === '/health') return send(200, { ok: true })
    if (url === '/global/health') return send(200, { healthy: true, version: '1.19.3' })
    return send(404, { error: 'not found' })
  })
  return new Promise<http.Server>((resolve, reject) => {
    server.once('error', reject)
    server.listen(port, '127.0.0.1', () => resolve(server))
  })
}

test('线程现场：栈快照展示、卡死候选自动抓取、手动快照与历史指标真实链路', async ({ page }) => {
  test.setTimeout(120_000)
  const port = await freePort()
  const stubPort = await freePort()
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'monitor-threads-e2e-'))
  const serverDir = path.join(root, 'server')
  fs.mkdirSync(serverDir, { recursive: true })
  const chatLog = path.join(serverDir, 'ai-chat.log')
  fs.writeFileSync(chatLog, 'INFO start\n', 'utf8')
  const dbPath = path.join(root, 'monitor.db')
  const token = 'E2E-THREADS-TOKEN-' + 'x'.repeat(24)
  let output = ''
  const capture = (chunk: Buffer) => { output = (output + chunk.toString()).slice(-8000) }
  let stub: http.Server | null = null
  let proc: ChildProcess | null = null
  const base = `http://127.0.0.1:${port}`
  try {
    stub = await startStub(stubPort)
    const stubBase = `http://127.0.0.1:${stubPort}`
    proc = spawn('python', ['-m', 'monitor.server'], {
      cwd: REPO_ROOT,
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
        MONITOR_HTTP_TIMEOUT_SEC: '2',
        MONITOR_THREAD_SNAPSHOT_ENABLED: '1',
        MONITOR_THREAD_CAPTURE_COOLDOWN_SEC: '60',
        ALERT_THREAD_STUCK_SEC: '2',
        OPENAPI_SPLIT: '0',
        PROXY_PORT: String(stubPort),
        BACKEND_URL: stubBase,
        MCP_HEALTH_URL: `${stubBase}/health`,
        OPENCODE_BASE_URL: stubBase,
        DB_HOST: '127.0.0.1',
        DB_PORT: String(await freePort()),
        AI_CHAT_LOG_FILE: chatLog,
      },
      stdio: ['ignore', 'pipe', 'pipe'],
    })
    proc.stdout?.on('data', capture)
    proc.stderr?.on('data', capture)
    const getFailure = () => {
      if (!proc) return ''
      if (proc.exitCode !== null || proc.signalCode !== null) {
        return `exited before ready (code=${proc.exitCode}, signal=${proc.signalCode})${output.trim() ? `\n${output.trim()}` : ''}`
      }
      return ''
    }
    await waitHealth(base, getFailure)
    await page.goto(base)
    await page.locator('[data-test="token-input"]').fill(token)
    await page.locator('[data-test="token-submit"]').click()
    await expect(page.locator('[data-test="overview"]')).toBeVisible()

    // 线程现场面板：角色摘要 + 线程表
    await expect(page.locator('[data-test="threads-meta"]')).toContainText('停滞≥2s', { timeout: 15_000 })
    const backendCard = page.locator('[data-test="thread-role-backend"]')
    await expect(backendCard).toContainText('主后端')
    await expect(backendCard).toContainText('线程 3')
    // 等待至少一个非空闲线程持续同一栈 >= 2s → 卡死候选
    await expect(backendCard).toContainText(/卡死候选 [1-9]/, { timeout: 15_000 })
    const row1 = page.locator('[data-test="thread-row"][data-thread-name="waitress-1"]').first()
    await expect(row1).toBeVisible({ timeout: 10_000 })
    await expect(row1).toContainText('其他')
    await expect(row1).toContainText('sse_events @ routes/ai_chat.py:2300')
    await expect(row1.locator('[data-test="thread-stuck-badge"]')).toBeVisible()
    // 展开栈帧看到实际调用链
    await row1.locator('[data-test="thread-stack-details"] summary').click()
    await expect(row1.locator('[data-test="thread-stack-details"] pre')).toContainText('server/routes/ai_chat.py:2300 in sse_events')
    await expect(row1.locator('[data-test="thread-stack-details"] pre')).toContainText('server/utils/db.py:60 in query')
    // 空闲线程不标卡死候选
    const idleRow = page.locator('[data-test="thread-row"][data-thread-name="waitress-2"]').first()
    await expect(idleRow).toContainText('空闲')
    await expect(idleRow.locator('[data-test="thread-stuck-badge"]')).toHaveCount(0)

    // 角色页签切换到 Proxy 看等待现场
    await page.locator('[data-test="thread-role-tab-proxy"]').click()
    const proxyRow = page.locator('[data-test="thread-row"][data-thread-name="Thread-1"]').first()
    await expect(proxyRow).toBeVisible({ timeout: 10_000 })
    await expect(proxyRow).toContainText('锁/条件等待')
    await expect(proxyRow).toContainText('subscribe_events')

    // 自动抓取：DB/服务正常但有线程卡死 → 快照列表出现自动记录
    const autoItem = page.locator('[data-test="thread-snapshot-item"]')
      .filter({ hasText: 'thread_stuck' }).filter({ hasText: '主后端' }).first()
    await expect(autoItem).toBeVisible({ timeout: 15_000 })

    // 手动抓取快照 → 列表新增 manual 记录 → 点击查看详情栈帧
    const manualResp = page.waitForResponse(r => r.url().includes('/api/threads/capture')
      && r.request().method() === 'POST')
    await page.locator('[data-test="threads-capture-btn"]').click()
    const captureResp = await manualResp
    expect(captureResp.status()).toBe(200)
    const manualItem = page.locator('[data-test="thread-snapshot-item"]')
      .filter({ hasText: 'manual' }).filter({ hasText: '主后端' }).first()
    await expect(manualItem).toBeVisible({ timeout: 10_000 })
    await manualItem.click()
    const detail = page.locator('[data-test="thread-snapshot-detail"]')
    await expect(detail).toBeVisible({ timeout: 10_000 })
    await expect(detail.locator('[data-test="thread-snapshot-title"]')).toContainText('快照 #')
    await expect(detail.locator('[data-test="thread-snapshot-title"]')).toContainText('manual')
    await expect(detail.locator('[data-test="thread-snapshot-table"]')).toContainText('waitress-1')
    await expect(detail.locator('[data-test="thread-snapshot-table"]')).toContainText('server/routes/ai_chat.py:2300 in sse_events')

    // 趋势图新增指标可选 + 请求真实走通
    await expect(page.locator('[data-test="history-metric"] option[value="runtime.threads_stuck"]')).toHaveCount(1)
    const histResp = page.waitForResponse(r => r.url().includes('/api/history')
      && r.url().includes(encodeURIComponent('runtime.threads_stuck')))
    await page.locator('[data-test="history-metric"]').selectOption('runtime.threads_stuck')
    expect((await histResp).status()).toBe(200)
  } finally {
    if (proc) await stopChild(proc)
    if (stub) await new Promise<void>(resolve => stub!.close(() => resolve()))
    await removeDirWithRetry(root)
  }
})
