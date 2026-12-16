/**
 * 运行时技能文件树 E2E（2026-10-15 文件编辑改造）：真页面 + 真全局技能目录。
 * skill-creator 是多目录技能（scripts/ + __pycache__/），验证：
 * 默认只展开根层 → 文件夹点击展开 → 搜索过滤+自动展开 → 展开全部。
 * 平台技能面板共用同一组件（本机平台技能库为空，其接入由组件测试覆盖）。
 */
import { test, expect } from '@playwright/test'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { gotoWithAuth, screenshot } from './helpers'

// skill-creator 是多目录技能夹具：本机全局技能目录为空时自建（用例结束删除），
// 避免依赖机器上是否预装某 OC 技能包而环境性失败。
const OC_GLOBAL_DIR = process.env.OPENCODE_GLOBAL_DIR
  || path.join(os.homedir(), '.config', 'opencode')
const SKILL_DIR = path.join(OC_GLOBAL_DIR, 'skill', 'skill-creator')
let fixtureCreated = false

test.beforeAll(() => {
  if (fs.existsSync(SKILL_DIR)) return
  fixtureCreated = true
  fs.mkdirSync(path.join(SKILL_DIR, 'scripts'), { recursive: true })
  fs.mkdirSync(path.join(SKILL_DIR, '__pycache__'), { recursive: true })
  fs.writeFileSync(path.join(SKILL_DIR, 'SKILL.md'),
    '---\nname: skill-creator\ndescription: E2E skill-creator fixture\n---\n\n# skill-creator\n', 'utf-8')
  fs.writeFileSync(path.join(SKILL_DIR, 'license.txt'), 'MIT\n', 'utf-8')
  fs.writeFileSync(path.join(SKILL_DIR, 'scripts', 'init_skill.py'), '# init skill\n', 'utf-8')
  fs.writeFileSync(path.join(SKILL_DIR, 'scripts', 'quick_validate.py'), '# quick validate\n', 'utf-8')
  fs.writeFileSync(path.join(SKILL_DIR, '__pycache__', 'init_skill.cpython-312.pyc'), '', 'utf-8')
})

test.afterAll(() => {
  if (fixtureCreated) fs.rmSync(SKILL_DIR, { recursive: true, force: true })
})

test('运行时技能文件：默认收起 / 文件夹展开 / 搜索过滤 / 展开全部', async ({ page }) => {
  test.setTimeout(120_000)
  await gotoWithAuth(page, '/admin/ai-settings?tab=runtime')

  // 技能列表分页（每页 10 条）→ 用页面检索框过滤到多目录技能 skill-creator
  const search = page.locator('[data-test="skill-search"]')
  await expect(search).toBeVisible({ timeout: 30_000 })
  await search.fill('skill-creator')
  const row = page.locator('tr', { hasText: 'skill-creator' }).first()
  await expect(row).toBeVisible({ timeout: 15_000 })
  await row.getByRole('button', { name: '文件' }).click()
  const dialog = page.locator('.el-dialog').filter({ hasText: '技能文件 — skill-creator' })
  await expect(dialog).toBeVisible({ timeout: 15_000 })

  // 默认只展开根层：根级文件与顶层文件夹可见，子文件未展开
  await expect(dialog.locator('[data-path="SKILL.md"]')).toBeVisible()
  await expect(dialog.locator('[data-path="license.txt"]')).toBeVisible()
  await expect(dialog.locator('[data-dir="scripts"]')).toBeVisible()
  await expect(dialog.locator('[data-path="scripts/init_skill.py"]')).toHaveCount(0)
  await screenshot(page, 'runtime-skill-files-collapsed')

  // 点击文件夹逐层展开
  await dialog.locator('[data-dir="scripts"]').click()
  await expect(dialog.locator('[data-path="scripts/init_skill.py"]')).toBeVisible()

  // 搜索：命中深层文件并自动展开祖先，未命中行消失
  await dialog.locator('[data-test="file-search"]').fill('quick_validate')
  await expect(dialog.locator('[data-path="scripts/quick_validate.py"]')).toBeVisible()
  await expect(dialog.locator('[data-path="SKILL.md"]')).toHaveCount(0)

  // 清空搜索 + 展开全部：全部文件可见
  await dialog.locator('[data-test="file-search"]').fill('')
  await dialog.locator('[data-test="expand-all"]').click()
  await expect(dialog.locator('[data-path="license.txt"]')).toBeVisible()
  await expect(dialog.locator('[data-dir="__pycache__"]')).toBeVisible()
  await screenshot(page, 'runtime-skill-files-expanded')

  // 折叠全部：回到根层
  await dialog.locator('[data-test="collapse-all"]').click()
  await expect(dialog.locator('[data-path="scripts/init_skill.py"]')).toHaveCount(0)
  await expect(dialog.locator('[data-path="SKILL.md"]')).toBeVisible()
})
