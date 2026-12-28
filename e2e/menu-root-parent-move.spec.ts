/**
 * 菜单管理：根目录数据菜单改挂到项目下（真实链路回归）。
 *
 * 背景：AI 建表工具默认把数据菜单挂在根目录（parent_id IS NULL）。旧版
 * MenuManager 的父级候选项遍历在 workspace 处提前 return，导致根目录数据
 * 菜单的「父级菜单」下拉里看不到任何项目、无法移入菜单树。本用例种一个
 * 根目录数据菜单 + 工作空间/项目，走真实浏览器把菜单改挂过去并核对落库。
 */
import { test, expect } from '@playwright/test'
import { dbSeed } from './ai-full/batch/toolbox'

test.setTimeout(90_000)

const ts = Date.now()
const SHORT = String(ts).slice(-8)
const PREFIX = `e2e-menu-root-${ts}`
const WS_ID = `${PREFIX}-ws`
const PROJECT_ID = `${PREFIX}-proj`
const DATA_ID = `${PREFIX}-data`
const WS_NAME = `E2E空间-${SHORT}`
const PROJECT_NAME = `E2E项目-${SHORT}`
const DATA_NAME = `E2E根数据-${SHORT}`
const PAGE_ID = `page-${PREFIX}`

function cleanup(): void {
  dbSeed(`DELETE FROM menus WHERE id LIKE '${PREFIX}%'`)
}

test.beforeAll(() => {
  cleanup()
  dbSeed(
    `INSERT INTO menus (id, name, menu_type, "order") VALUES ('${WS_ID}', '${WS_NAME}', 'workspace', 50);` +
    `INSERT INTO menus (id, name, menu_type, parent_id, "order") VALUES ('${PROJECT_ID}', '${PROJECT_NAME}', 'project', '${WS_ID}', 1);` +
    `INSERT INTO menus (id, name, menu_type, parent_id, page_id, path, "order", roles) ` +
    `VALUES ('${DATA_ID}', '${DATA_NAME}', 'data', NULL, '${PAGE_ID}', '/${PREFIX}', 1, '["admin","developer","guest"]')`,
  )
})

test.afterAll(() => {
  cleanup()
})

async function loginAsAdmin(page: import('@playwright/test').Page): Promise<void> {
  await page.goto('/')
  await page.fill('input[placeholder*="用户名"]', 'admin')
  await page.fill('input[placeholder*="密码"]', 'admin123')
  await page.getByRole('button', { name: /登\s*录/ }).click()
  await page.getByRole('button', { name: /登\s*录/ }).waitFor({ state: 'hidden', timeout: 20_000 })
}

test('根目录数据菜单在菜单管理里可改挂到项目下', async ({ page }) => {
  await loginAsAdmin(page)
  await page.goto('/admin/menu')
  await page.locator('.el-tree-node__content .node-label', { hasText: DATA_NAME }).waitFor({ timeout: 20_000 })
  await page.locator('.el-tree-node__content .node-label', { hasText: DATA_NAME }).click()

  await expect(page.locator('.form-card')).toContainText('编辑菜单')

  // 父级菜单下拉必须出现嵌套在工作空间下的项目候选
  const parentItem = page.locator('.el-form-item').filter({
    has: page.locator('.el-form-item__label', { hasText: '父级菜单' }),
  })
  await parentItem.locator('.el-select').click()
  const option = page.locator('.el-select-dropdown__item:visible', { hasText: PROJECT_NAME })
  await expect(option).toBeVisible({ timeout: 10_000 })
  await expect(option).toContainText(WS_NAME)
  await option.click()

  await page.getByRole('button', { name: '更新', exact: true }).click()
  await expect(page.locator('.el-message--success')).toContainText('更新成功', { timeout: 15_000 })

  // 落库校验：parent_id 与 project_id 都指向目标项目
  const rows = dbSeed(`SELECT parent_id, project_id FROM menus WHERE id = '${DATA_ID}'`)
  expect(rows).toHaveLength(1)
  expect(rows[0][0]).toBe(PROJECT_ID)
  expect(rows[0][1]).toBe(PROJECT_ID)
})
