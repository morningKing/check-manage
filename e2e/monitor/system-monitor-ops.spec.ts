import { test, expect } from '@playwright/test'
import { spawn, spawnSync, type ChildProcess } from 'node:child_process'
import crypto from 'node:crypto'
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
        console.warn(`[monitor-ops-e2e] cleanup skipped: ${(err as Error).message}`)
        return
      }
      await new Promise(r => setTimeout(r, 200 * (attempt + 1)))
    }
  }
}

function assertGit(result: ReturnType<typeof spawnSync>, label: string) {
  if (result.status !== 0) {
    throw new Error(`git ${label} failed: ${String(result.stderr || result.stdout)}`)
  }
}

function crc32(buf: Buffer): number {
  let c = 0xFFFFFFFF
  for (let i = 0; i < buf.length; i += 1) {
    c ^= buf[i]
    for (let k = 0; k < 8; k += 1) {
      c = (c >>> 1) ^ (0xEDB88320 & -(c & 1))
    }
  }
  return (c ^ 0xFFFFFFFF) >>> 0
}

function makeStoredZip(entries: Record<string, string>): Buffer {
  const locals: Buffer[] = []
  const centrals: Buffer[] = []
  let offset = 0
  for (const [name, content] of Object.entries(entries)) {
    const nameBuf = Buffer.from(name, 'utf8')
    const data = Buffer.from(content, 'utf8')
    const crc = crc32(data)
    const local = Buffer.alloc(30 + nameBuf.length)
    local.writeUInt32LE(0x04034b50, 0)
    local.writeUInt16LE(20, 4)
    local.writeUInt16LE(0x0800, 6)
    local.writeUInt16LE(0, 8)
    local.writeUInt32LE(crc, 14)
    local.writeUInt32LE(data.length, 18)
    local.writeUInt32LE(data.length, 22)
    local.writeUInt16LE(nameBuf.length, 26)
    local.writeUInt16LE(0, 28)
    nameBuf.copy(local, 30)
    locals.push(local, data)
    const central = Buffer.alloc(46 + nameBuf.length)
    central.writeUInt32LE(0x02014b50, 0)
    central.writeUInt16LE(20, 4)
    central.writeUInt16LE(20, 6)
    central.writeUInt16LE(0x0800, 8)
    central.writeUInt16LE(0, 10)
    central.writeUInt32LE(crc, 16)
    central.writeUInt32LE(data.length, 20)
    central.writeUInt32LE(data.length, 24)
    central.writeUInt16LE(nameBuf.length, 28)
    central.writeUInt32LE(offset, 42)
    nameBuf.copy(central, 46)
    centrals.push(central)
    offset += local.length + data.length
  }
  const centralBuf = Buffer.concat(centrals)
  const eocd = Buffer.alloc(22)
  eocd.writeUInt32LE(0x06054b50, 0)
  eocd.writeUInt16LE(centrals.length, 8)
  eocd.writeUInt16LE(centrals.length, 10)
  eocd.writeUInt32LE(centralBuf.length, 12)
  eocd.writeUInt32LE(offset, 16)
  return Buffer.concat([...locals, centralBuf, eocd])
}

test('项目部署 + 环境配置修改器真实链路', async ({ page }) => {
  test.setTimeout(120_000)
  page.on('dialog', dialog => { void dialog.accept() })
  const port = await freePort()
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'monitor-ops-e2e-'))
  const repo = path.join(root, 'deploy')
  const remote = path.join(root, 'remote.git')
  const pusher = path.join(root, 'pusher')
  const gitOpts = { cwd: root, encoding: 'utf8' as const }
  assertGit(spawnSync('git', ['init', '--bare', '-b', 'main', 'remote.git'], gitOpts), 'init bare')
  assertGit(spawnSync('git', ['clone', 'remote.git', 'deploy'], gitOpts), 'clone deploy')
  assertGit(spawnSync('git', ['config', 'user.email', 'e2e@example.test'], { ...gitOpts, cwd: repo }), 'config email')
  assertGit(spawnSync('git', ['config', 'user.name', 'E2E'], { ...gitOpts, cwd: repo }), 'config name')
  fs.writeFileSync(path.join(repo, 'version.txt'), 'v1\n', 'utf8')
  assertGit(spawnSync('git', ['add', 'version.txt'], { ...gitOpts, cwd: repo }), 'add v1')
  assertGit(spawnSync('git', ['commit', '-m', 'v1'], { ...gitOpts, cwd: repo }), 'commit v1')
  assertGit(spawnSync('git', ['push', '-u', 'origin', 'main'], { ...gitOpts, cwd: repo }), 'push v1')
  assertGit(spawnSync('git', ['clone', 'remote.git', 'pusher'], gitOpts), 'clone pusher')
  assertGit(spawnSync('git', ['config', 'user.email', 'e2e@example.test'], { ...gitOpts, cwd: pusher }), 'config email2')
  assertGit(spawnSync('git', ['config', 'user.name', 'E2E'], { ...gitOpts, cwd: pusher }), 'config name2')
  fs.writeFileSync(path.join(pusher, 'version.txt'), 'v2\n', 'utf8')
  assertGit(spawnSync('git', ['add', 'version.txt'], { ...gitOpts, cwd: pusher }), 'add v2')
  assertGit(spawnSync('git', ['commit', '-m', 'v2'], { ...gitOpts, cwd: pusher }), 'commit v2')
  assertGit(spawnSync('git', ['push'], { ...gitOpts, cwd: pusher }), 'push v2')

  const serverDir = path.join(repo, 'server')
  fs.mkdirSync(serverDir, { recursive: true })
  const serverEnv = path.join(serverDir, '.env')
  const monitorEnv = path.join(root, 'monitor.env')
  const dbSecret = `fake-${crypto.randomBytes(12).toString('hex')}`
  const newDbSecret = `fake-${crypto.randomBytes(12).toString('hex')}`
  const passKey = ['DB', 'PASSWORD'].join('_')
  fs.writeFileSync(
    serverEnv,
    `# server env comment\nAI_BATCH_CONCURRENCY=3\n${passKey}=${dbSecret}\nEMPTY_SETTING=\n`,
    'utf8',
  )
  const token = `E2E-TOKEN-${'x'.repeat(24)}`
  fs.writeFileSync(monitorEnv, `# monitor env\nMONITOR_TOKEN=${token}\nALERT_ENABLED=1\n`, 'utf8')
  const startScript = path.join(repo, 'start.sh')
  fs.writeFileSync(
    startScript,
    '#!/usr/bin/env bash\necho "stub args:$*"\nexit 0\n',
    { encoding: 'utf8' },
  )
  const dbPath = path.join(root, 'monitor.db')
  const chatLog = path.join(serverDir, 'ai-chat.log')
  fs.writeFileSync(chatLog, 'hello\n', 'utf8')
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
      MONITOR_DEPLOY_ROOT: repo,
      MONITOR_ENV_FILE: monitorEnv,
      MONITOR_STACK_ENV_FILE: serverEnv,
      DEPLOY_ENABLED: '1',
      AUTOHEAL_ENABLED: '0',
      MONITOR_SAMPLE_INTERVAL_SEC: '2',
      MONITOR_PERSIST_INTERVAL_SEC: '5',
      MONITOR_DB_SAMPLE_INTERVAL_SEC: '5',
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

    // ---- 环境配置修改器 ----
    await page.locator('[data-test="tab-config"]').click()
    await expect(page.locator('[data-test="config-view"]')).toBeVisible()
    await expect(page.locator('[data-test="config-file-server"]')).toContainText('server/.env')
    await expect(page.locator('[data-test="config-file-monitor"]')).toContainText('monitor/.env')
    const concurrency = page.locator('[data-test="config-input"][data-key="AI_BATCH_CONCURRENCY"]')
    await expect(concurrency).toHaveValue('3')
    await expect(page.locator('[data-test="config-row-DB_PASSWORD"]')).toContainText('已配置')
    await expect(page.locator('[data-test="config-secret-input"][data-key="DB_PASSWORD"]')).toHaveValue('')
    await expect(page.locator('body')).not.toContainText(dbSecret)
    await expect(page.locator('body')).not.toContainText(token)

    await concurrency.fill('6')
    await expect(page.locator('[data-test="config-dirty"]')).toContainText('未保存')
    await page.locator('[data-test="config-secret-input"][data-key="DB_PASSWORD"]').fill(newDbSecret)
    await page.locator('[data-test="config-save"]').click()
    await expect(page.locator('[data-test="config-restart-notice"]')).toContainText('重启主项目')
    await expect(page.locator('[data-test="config-error"]')).toHaveText('')
    await expect.poll(() => fs.readFileSync(serverEnv, 'utf8')).toContain('AI_BATCH_CONCURRENCY=6')
    const envAfterSecret = fs.readFileSync(serverEnv, 'utf8')
    expect(envAfterSecret).toContain(`${passKey}=${newDbSecret}`)
    expect(envAfterSecret.startsWith('# server env comment\n')).toBe(true)
    await expect(page.locator('body')).not.toContainText(newDbSecret)
    await expect(page.locator('[data-test="config-secret-input"][data-key="DB_PASSWORD"]')).toHaveValue('')
    await expect(page.locator('[data-test="config-row-DB_PASSWORD"]')).toContainText('已配置')

    await page.locator('[data-test="config-new-key"]').fill('E2E_NEW_SETTING')
    await page.locator('[data-test="config-new-value"]').fill('abc')
    await page.locator('[data-test="config-add"]').click()
    await expect(page.locator('[data-test="config-new-row-key"]')).toHaveValue('E2E_NEW_SETTING')
    await page.locator('[data-test="config-unset-EMPTY_SETTING"]').click()
    await page.locator('[data-test="config-save"]').click()
    await expect.poll(() => fs.readFileSync(serverEnv, 'utf8')).toContain('E2E_NEW_SETTING=abc')
    expect(fs.readFileSync(serverEnv, 'utf8')).not.toContain('EMPTY_SETTING')

    await page.locator('[data-test="config-file-monitor"]').click()
    await expect(page.locator('[data-test="config-row-MONITOR_TOKEN"]')).toContainText('已配置')
    await expect(page.locator('[data-test="config-secret-input"][data-key="MONITOR_TOKEN"]')).toHaveValue('')
    await page.locator('[data-test="config-input"][data-key="ALERT_ENABLED"]').fill('0')
    await page.locator('[data-test="config-save"]').click()
    await expect(page.locator('[data-test="config-restart-notice"]')).toContainText('重启监控进程')
    await expect.poll(() => fs.readFileSync(monitorEnv, 'utf8')).toContain('ALERT_ENABLED=0')
    expect(fs.readFileSync(monitorEnv, 'utf8')).toContain(`MONITOR_TOKEN=${token}`)

    // ---- 项目部署 ----
    await page.locator('[data-test="tab-deploy"]').click()
    await expect(page.locator('[data-test="deploy-view"]')).toBeVisible()
    await expect(page.locator('[data-test="deploy-status"]')).toContainText('部署根目录')
    await expect(page.locator('[data-test="deploy-status"]')).toContainText('dist: 不存在')

    // git pull（真实本地裸仓库 -> 快进到 v2）
    await page.locator('[data-test="deploy-git-pull"]').click()
    await expect(page.locator('[data-test="deploy-git-output"]')).toContainText('当前提交', { timeout: 15_000 })
    await expect.poll(() => fs.readFileSync(path.join(repo, 'version.txt'), 'utf8')).toBe('v2\n')

    // 上传 dist zip（根目录布局）替换旧 dist
    const oldDist = path.join(repo, 'dist')
    fs.mkdirSync(oldDist, { recursive: true })
    fs.writeFileSync(path.join(oldDist, 'index.html'), 'old', 'utf8')
    const zipPath = path.join(root, 'dist.zip')
    fs.writeFileSync(zipPath, makeStoredZip({
      'index.html': '<html>new dist</html>',
      'assets/app.js': 'console.log("ok")',
    }))
    await page.locator('[data-test="deploy-dist-file"]').setInputFiles(zipPath)
    await page.locator('[data-test="deploy-dist-upload"]').click()
    await expect(page.locator('[data-test="deploy-dist-output"]')).toContainText('布局 root', { timeout: 15_000 })
    expect(fs.readFileSync(path.join(repo, 'dist', 'index.html'), 'utf8')).toBe('<html>new dist</html>')
    await expect(page.locator('[data-test="deploy-status"]')).toContainText('index.html 就绪')

    // 一键启动（stub start.sh，后台执行并写 deploy-start.log）
    await page.locator('[data-test="deploy-start"]').click()
    await expect(page.locator('[data-test="deploy-log"]')).toContainText('stub args:--skip-build', { timeout: 15_000 })
    await expect(page.locator('[data-test="deploy-start-status"]')).toContainText('已退出', { timeout: 15_000 })
  } catch (err) {
    const diag = diagnostics()
    if (diag) console.error(`[monitor-ops-e2e] diagnostics:\n${diag}`)
    throw err
  } finally {
    await stopChild(proc)
    await removeDirWithRetry(root)
  }
})
