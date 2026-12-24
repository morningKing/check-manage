import { test, expect } from '@playwright/test'
import { spawn, spawnSync, type ChildProcess } from 'node:child_process'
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
  try {
    proc.kill()
  } catch {}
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

function killPidFile(pidFile: string) {
  try {
    if (!fs.existsSync(pidFile)) return
    const pid = Number(fs.readFileSync(pidFile, 'utf8').trim())
    if (!Number.isInteger(pid) || pid <= 0) return
    if (process.platform === 'win32') {
      spawnSync('taskkill', ['/pid', String(pid), '/T', '/F'], { stdio: 'ignore' })
    } else {
      try { process.kill(pid, 'SIGKILL') } catch {}
    }
  } catch {}
}

async function removeDirWithRetry(dir: string) {
  for (let attempt = 0; attempt < 6; attempt += 1) {
    try {
      fs.rmSync(dir, { recursive: true, force: true, maxRetries: 5, retryDelay: 200 })
      return
    } catch (err) {
      if (attempt === 5) {
        console.warn(`[monitor-autoheal-e2e] cleanup skipped: ${(err as Error).message}`)
        return
      }
      await new Promise(r => setTimeout(r, 200 * (attempt + 1)))
    }
  }
}

function baseEnv(root: string, port: number, token: string, targetRole: string) {
  return {
    ...process.env,
    MONITOR_HOST: '127.0.0.1',
    MONITOR_PORT: String(port),
    MONITOR_TOKEN: token,
    MONITOR_DB_PATH: path.join(root, 'monitor.db'),
    MONITOR_DEPLOY_ROOT: root,
    MONITOR_ENV_FILE: path.join(root, 'monitor.env'),
    MONITOR_STACK_ENV_FILE: path.join(root, 'server', '.env'),
    DEPLOY_ENABLED: '1',
    AUTOHEAL_ENABLED: '1',
    AUTOHEAL_ROLES: targetRole,
    AUTOHEAL_MISSING_THRESHOLD: '2',
    AUTOHEAL_COOLDOWN_SEC: '30',
    MONITOR_SAMPLE_INTERVAL_SEC: '1',
    MONITOR_PERSIST_INTERVAL_SEC: '5',
    MONITOR_DB_SAMPLE_INTERVAL_SEC: '5',
    HARNESS_TARGET_ROLE: targetRole,
    PROXY_PORT: '19999',
    BACKEND_URL: 'http://127.0.0.1:19998',
    MCP_HEALTH_URL: 'http://127.0.0.1:19997/health',
    OPENCODE_BASE_URL: 'http://127.0.0.1:19996',
    DB_HOST: '127.0.0.1',
    DB_PORT: '19995',
    AI_CHAT_LOG_FILE: path.join(root, 'server', 'ai-chat.log'),
  }
}

function spawnHarness(root: string, port: number, token: string, targetRole: string) {
  const proc = spawn('python', ['e2e/monitor/autoheal_harness.py'], {
    cwd: REPO_ROOT,
    env: baseEnv(root, port, token, targetRole),
    stdio: ['ignore', 'pipe', 'pipe'],
  })
  let output = ''
  const capture = (chunk: Buffer) => { output = (output + chunk.toString()).slice(-8000) }
  proc.stdout?.on('data', capture)
  proc.stderr?.on('data', capture)
  let spawnError: Error | null = null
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
  return { proc, diagnostics, startupFailure }
}

test('自动自愈：缺失角色自动拉起并恢复为 running', async ({ page }) => {
  test.setTimeout(90_000)
  const port = await freePort()
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'monitor-autoheal-mcp-'))
  const serverDir = path.join(root, 'server')
  fs.mkdirSync(path.join(serverDir, 'scripts'), { recursive: true })
  fs.writeFileSync(path.join(serverDir, '.env'),
    'BACKEND_WATCHDOG_INTERVAL_SEC=3\nOPENAPI_SPLIT=0\n', 'utf8')
  fs.writeFileSync(path.join(serverDir, 'ai-chat.log'), 'INFO start\n', 'utf8')
  const helper = path.join(serverDir, 'scripts', 'recover_component.py')
  fs.writeFileSync(helper, [
    'import json, subprocess, sys',
    'from pathlib import Path',
    'root = Path(__file__).resolve().parents[2]',
    "role = sys.argv[1] if len(sys.argv) > 1 else ''",
    "with (root / 'calls.log').open('a', encoding='utf-8') as f:",
    '    f.write(role + "\\n")',
    "pid_file = root / 'harness-target.pid'",
    'proc = subprocess.Popen(',
    "    [sys.executable, '-c', 'import time; time.sleep(120)'],",
    '    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)',
    "pid_file.write_text(str(proc.pid), encoding='utf-8')",
    "print('RECOVER_RESULT ' + json.dumps({'ok': True, 'pid': proc.pid}), flush=True)",
    '',
  ].join('\n'), 'utf8')
  const token = `E2E-TOKEN-${'x'.repeat(24)}`
  const { proc, diagnostics, startupFailure } = spawnHarness(root, port, token, 'mcp')
  const base = `http://127.0.0.1:${port}`
  try {
    await waitHealth(base, startupFailure)
    await page.goto(base)
    await page.locator('[data-test="token-input"]').fill(token)
    await page.locator('[data-test="token-submit"]').click()
    await expect(page.locator('[data-test="overview"]')).toBeVisible()
    await expect(page.locator('[data-test="autoheal-summary"]')).toContainText('自动自愈：开启')
    await expect(page.locator('[data-test="autoheal-summary"]')).toContainText('连续 2 次缺失触发')
    await expect(page.locator('[data-test="proc-heal-postgres"]')).toContainText('外部服务')
    await expect(page.locator('[data-test="proc-heal-suggest-editor"]')).toContainText('proxy reconcile')

    await expect.poll(() => {
      const file = path.join(root, 'calls.log')
      return fs.existsSync(file) ? fs.readFileSync(file, 'utf8') : ''
    }, { timeout: 20_000 }).toContain('mcp')
    await expect(page.locator('[data-test="proc-heal-mcp"]')).toContainText('已恢复', { timeout: 20_000 })
    await expect(page.locator('[data-test="proc-row-mcp"]')).toContainText('running', { timeout: 20_000 })
    await expect(page.locator('[data-test="proc-row-mcp"]')).not.toHaveClass(/missing/)
  } catch (err) {
    const diag = diagnostics()
    if (diag) console.error(`[monitor-autoheal-e2e] diagnostics:\n${diag}`)
    throw err
  } finally {
    await stopChild(proc)
    killPidFile(path.join(root, 'harness-target.pid'))
    await removeDirWithRetry(root)
  }
})

test('自动自愈：proxy 缺失触发 start.sh 整栈启动', async ({ page }) => {
  test.setTimeout(90_000)
  const port = await freePort()
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'monitor-autoheal-proxy-'))
  const serverDir = path.join(root, 'server')
  fs.mkdirSync(serverDir, { recursive: true })
  fs.mkdirSync(path.join(root, 'dist'), { recursive: true })
  fs.writeFileSync(path.join(root, 'dist', 'index.html'), '<html>ok</html>', 'utf8')
  fs.writeFileSync(path.join(serverDir, '.env'),
    'BACKEND_WATCHDOG_INTERVAL_SEC=3\nOPENAPI_SPLIT=0\n', 'utf8')
  fs.writeFileSync(path.join(serverDir, 'ai-chat.log'), 'INFO start\n', 'utf8')
  fs.writeFileSync(path.join(root, 'start.sh'),
    '#!/usr/bin/env bash\nprintf "%s\\n" "$*" > start-called.log\necho "stub start $*"\n',
    { encoding: 'utf8' })
  const token = `E2E-TOKEN-${'x'.repeat(24)}`
  const { proc, diagnostics, startupFailure } = spawnHarness(root, port, token, 'proxy')
  const base = `http://127.0.0.1:${port}`
  try {
    await waitHealth(base, startupFailure)
    await page.goto(base)
    await page.locator('[data-test="token-input"]').fill(token)
    await page.locator('[data-test="token-submit"]').click()
    await expect(page.locator('[data-test="overview"]')).toBeVisible()
    await expect(page.locator('[data-test="proc-heal-proxy"]')).toContainText('已恢复', { timeout: 25_000 })
    await expect.poll(() => {
      const file = path.join(root, 'start-called.log')
      return fs.existsSync(file) ? fs.readFileSync(file, 'utf8') : ''
    }, { timeout: 20_000 }).toContain('--skip-build')
  } catch (err) {
    const diag = diagnostics()
    if (diag) console.error(`[monitor-autoheal-e2e] diagnostics:\n${diag}`)
    throw err
  } finally {
    await stopChild(proc)
    await removeDirWithRetry(root)
  }
})
