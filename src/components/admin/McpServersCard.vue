<!-- AI 会话的 MCP 服务管理卡片（原 AI 配置页迁入，与 AI 技能管理合并展示）。
     包含平台内置 MCP（开关 + 连接健康）与外部 MCP 服务的增删改查，
     全部合并进每个 AI 会话的 opencode.json，只对新建/清空的会话生效。 -->
<template>
  <el-card class="mcp-card">
    <template #header>
      <div class="mcp-card__header">
        <h2>MCP 服务</h2>
        <el-button type="primary" size="small" style="margin-left: auto" @click="openMcpDialog()">
          添加外部 MCP
        </el-button>
      </div>
    </template>

    <p class="hint hint--block">
      此处管理 AI 会话可用的 MCP 服务，均会合并进每个 AI 会话的 <code>opencode.json</code>。修改后对**新建 / 清空（重置）**的会话生效，已有会话不回改。开启了「请求头凭据托管」的服务例外：凭据刷新后，各会话在下一回合开始时自动用上新值。
    </p>

    <!-- 平台内置 MCP：与外部服务同一张卡片里管理（开关 + 连接健康） -->
    <div class="internal-mcp">
      <div class="internal-mcp__row">
        <el-tag type="success" size="small">内置</el-tag>
        <span class="mono internal-mcp__name">{{ internalMcp.name }}</span>
        <span class="mono internal-mcp__url">{{ internalMcp.url }}</span>
        <el-tag
          v-if="internalHealth"
          :type="internalHealth.ok ? 'success' : 'danger'"
          size="small"
        >
          {{ internalHealth.ok ? `已连接（${internalHealth.latencyMs}ms）` : '连接失败' }}
        </el-tag>
        <el-button size="small" text :loading="healthLoading" @click="checkInternalHealth">
          检测连接
        </el-button>
        <el-button size="small" text @click="govOpen = true">工具治理</el-button>
        <el-switch
          :model-value="internalMcp.enabled"
          style="margin-left: auto"
          @change="(v: string | number | boolean) => toggleInternal(!!v)"
        />
      </div>
      <div class="internal-mcp__desc">
        平台自带 MCP，是 AI 助手数据查询、长期记忆、执行轨迹分析等平台工具的来源。禁用后仅影响之后新建/清空的会话；期间「执行轨迹分析」会拒绝执行并提示。工具级开关（角色×矩阵，即时生效）见「工具治理」。
      </div>
    </div>

    <el-table :data="mcpServers" v-loading="mcpLoading" size="small" empty-text="暂无外部 MCP 服务">
      <el-table-column prop="name" label="名称" min-width="120" />
      <el-table-column prop="type" label="类型" width="90">
        <template #default="{ row }">{{ row.type === 'remote' ? '远程' : '本地' }}</template>
      </el-table-column>
      <el-table-column label="地址 / 命令" min-width="220">
        <template #default="{ row }">
          <span class="mono">{{ row.type === 'remote' ? row.url : row.command.join(' ') }}</span>
        </template>
      </el-table-column>
      <el-table-column label="凭据" min-width="190">
        <template #default="{ row }">
          <div v-if="credentialOf(row)" class="cred-cell">
            <el-tag size="small" :type="credentialOf(row)!.lastStatus === 'failed' ? 'danger' : 'info'">
              托管
            </el-tag>
            <span class="cred-cell__meta">v{{ credentialOf(row)!.version }}</span>
            <span v-if="credentialOf(row)!.lastStatus === 'failed'" class="cred-cell__error"
                  :title="credentialOf(row)!.lastError || ''">上次刷新失败</span>
            <el-button size="small" text :loading="refreshing === row.id" @click="refreshCredential(row)">
              刷新
            </el-button>
          </div>
          <span v-else class="cred-cell__none">—</span>
        </template>
      </el-table-column>
      <el-table-column label="启用" width="80">
        <template #default="{ row }">
          <el-switch :model-value="row.enabled" @change="(v: string | number | boolean) => toggleMcp(row, !!v)" />
        </template>
      </el-table-column>
      <el-table-column label="操作" width="130">
        <template #default="{ row }">
          <el-button size="small" text @click="openMcpDialog(row)">编辑</el-button>
          <el-button size="small" text type="danger" @click="removeMcp(row)">删除</el-button>
        </template>
      </el-table-column>
    </el-table>
  </el-card>

  <el-dialog v-model="mcpDialog.open" :title="mcpDialog.id ? '编辑 MCP 服务' : '添加 MCP 服务'" width="560px">
    <el-form label-width="92px">
      <el-form-item label="名称" required>
        <el-input v-model="mcpForm.name" placeholder="唯一名称，用作 opencode.json 的 key" />
      </el-form-item>
      <el-form-item label="类型">
        <el-radio-group v-model="mcpForm.type">
          <el-radio-button value="remote">远程 (URL)</el-radio-button>
          <el-radio-button value="local">本地 (命令)</el-radio-button>
        </el-radio-group>
      </el-form-item>
      <el-form-item v-if="mcpForm.type === 'remote'" label="URL" required>
        <el-input v-model="mcpForm.url" placeholder="https://host/mcp" />
      </el-form-item>
      <el-form-item v-if="mcpForm.type === 'remote'" label="请求头">
        <el-input v-model="mcpForm.headersText" type="textarea" :rows="3"
          placeholder="每行一个 KEY=值（可选），如 Authorization=Bearer xxx" />
      </el-form-item>
      <McpCredentialSection v-if="mcpForm.type === 'remote'" v-model="mcpForm.credential" />
      <el-form-item v-if="mcpForm.type === 'local'" label="命令" required>
        <el-input v-model="mcpForm.commandText" type="textarea" :rows="3"
          placeholder="每行一个参数，例如：&#10;npx&#10;-y&#10;some-mcp-server" />
      </el-form-item>
      <el-form-item v-if="mcpForm.type === 'local'" label="环境变量">
        <el-input v-model="mcpForm.envText" type="textarea" :rows="3"
          placeholder="每行一个 KEY=值（可选）" />
      </el-form-item>
      <el-form-item label="启用">
        <el-switch v-model="mcpForm.enabled" />
      </el-form-item>
    </el-form>
    <template #footer>
      <el-button @click="mcpDialog.open = false">取消</el-button>
      <el-button v-if="mcpDialog.id && credentialActive" :loading="mcpSaving" @click="testCredential">
        测试脚本
      </el-button>
      <el-button type="primary" :loading="mcpSaving" @click="saveMcp">保存</el-button>
    </template>
  </el-dialog>

  <McpToolGovernanceDrawer v-model="govOpen" />
</template>

<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import {
  listMcpServers, createMcpServer, updateMcpServer, deleteMcpServer,
  getInternalMcpHealth, setInternalMcpEnabled, refreshMcpCredential, credentialOf,
  type McpServer, type InternalMcp, type InternalMcpHealth, type McpCredentialRefreshStatus,
  type McpCredential, type McpCredentialInput,
} from '@/api/aiMcpServers'
import McpToolGovernanceDrawer from './McpToolGovernanceDrawer.vue'
import McpCredentialSection from './McpCredentialSection.vue'

// --- External MCP servers ---------------------------------------------------
const mcpServers = ref<McpServer[]>([])
const mcpLoading = ref(false)
const mcpSaving = ref(false)
const refreshing = ref<string | null>(null)
const mcpDialog = reactive<{ open: boolean; id: string | null }>({ open: false, id: null })
const mcpForm = reactive({
  name: '', type: 'remote' as 'remote' | 'local', url: '',
  headersText: '', commandText: '', envText: '', enabled: true,
  // 请求头凭据托管配置；{} = 未托管。配置段回传的只有配置键，运行态由后端合并
  credential: {} as McpCredentialInput,
})
const credentialActive = computed(() => Object.keys(mcpForm.credential || {}).length > 0)

// --- Internal (platform) MCP server -----------------------------------------
const internalMcp = ref<InternalMcp>({ name: 'check-manage', url: '', enabled: true })
const internalHealth = ref<InternalMcpHealth | null>(null)
const healthLoading = ref(false)
const govOpen = ref(false)

async function checkInternalHealth() {
  healthLoading.value = true
  try {
    internalHealth.value = await getInternalMcpHealth()
  } catch (e: any) {
    // 网络层失败（502）：后端已探测过，这里把结果标成不可达
    internalHealth.value = { ok: false, error: e?.response?.data?.error || e?.message || '探测失败', url: internalMcp.value.url }
  } finally {
    healthLoading.value = false
  }
}

async function toggleInternal(enabled: boolean) {
  if (!enabled) {
    try {
      await ElMessageBox.confirm(
        '禁用内置 MCP 后，新建/清空的 AI 会话将无法使用数据查询、长期记忆、执行轨迹分析等平台工具。确认禁用？',
        '禁用内置 MCP',
        { confirmButtonText: '禁用', cancelButtonText: '取消', type: 'warning' },
      )
    } catch { return }
  }
  try {
    const r = await setInternalMcpEnabled(enabled)
    internalMcp.value.enabled = r.enabled
    ElMessage.success(enabled ? '已启用，对之后新建/清空的会话生效' : '已禁用，对之后新建/清空的会话生效')
  } catch (e: any) {
    ElMessage.error(e?.response?.data?.error || '更新失败')
  }
}

function parseKv(text: string): Record<string, string> {
  const out: Record<string, string> = {}
  for (const line of text.split('\n')) {
    const t = line.trim()
    if (!t) continue
    const i = t.indexOf('=')
    if (i < 0) continue
    out[t.slice(0, i).trim()] = t.slice(i + 1).trim()
  }
  return out
}
function kvToText(o: Record<string, string> | undefined): string {
  return Object.entries(o || {}).map(([k, v]) => `${k}=${v}`).join('\n')
}
function parseLines(text: string): string[] {
  return text.split('\n').map((s) => s.trim()).filter(Boolean)
}

async function loadMcp() {
  mcpLoading.value = true
  try {
    const r = await listMcpServers()
    mcpServers.value = r.servers
    if (r.internal) internalMcp.value = r.internal
  } catch { /* surfaced */ } finally { mcpLoading.value = false }
}

function openMcpDialog(row?: McpServer) {
  if (row) {
    mcpDialog.id = row.id
    mcpForm.name = row.name
    mcpForm.type = row.type
    mcpForm.url = row.url
    mcpForm.headersText = kvToText(row.headers)
    mcpForm.commandText = (row.command || []).join('\n')
    mcpForm.envText = kvToText(row.environment)
    mcpForm.enabled = row.enabled
    mcpForm.credential = { ...(row.credential || {}) }
  } else {
    mcpDialog.id = null
    mcpForm.name = ''
    mcpForm.type = 'remote'
    mcpForm.url = ''
    mcpForm.headersText = ''
    mcpForm.commandText = ''
    mcpForm.envText = ''
    mcpForm.enabled = true
    mcpForm.credential = {}
  }
  mcpDialog.open = true
}

function mcpPayload() {
  return {
    name: mcpForm.name.trim(),
    type: mcpForm.type,
    url: mcpForm.type === 'remote' ? mcpForm.url.trim() : '',
    command: mcpForm.type === 'local' ? parseLines(mcpForm.commandText) : [],
    headers: mcpForm.type === 'remote' ? parseKv(mcpForm.headersText) : {},
    environment: mcpForm.type === 'local' ? parseKv(mcpForm.envText) : {},
    enabled: mcpForm.enabled,
    // 凭据托管只支持远程服务：本地类型一律传 {}（= 取消托管）
    credential: mcpForm.type === 'remote' ? mcpForm.credential : {},
  }
}

/** 返回需要提示的问题；null = 可以保存。 */
function validateMcp(body: ReturnType<typeof mcpPayload>): string | null {
  if (!body.name) return '请填写名称'
  if (body.type === 'remote' && !body.url) return '请填写 URL'
  if (body.type === 'local' && !body.command.length) return '请填写命令'
  const cred = body.credential as Partial<McpCredential> | undefined
  if (cred && Object.keys(cred).length) {
    if (!String(cred.header || '').trim() || !(cred.refresh?.command?.length)) {
      return '凭据托管已开启：请填写凭据请求头与刷新脚本，或关闭托管'
    }
  }
  return null
}

/** 校验并落库；成功返回 true。弹窗的开合与提示由调用方决定。 */
async function persistMcp(): Promise<boolean> {
  const body = mcpPayload()
  const problem = validateMcp(body)
  if (problem) { ElMessage.warning(problem); return false }
  mcpSaving.value = true
  try {
    if (mcpDialog.id) await updateMcpServer(mcpDialog.id, body)
    else await createMcpServer(body)
    return true
  } catch (e: any) {
    ElMessage.error(e?.response?.data?.error || '保存失败')
    return false
  } finally {
    mcpSaving.value = false
  }
}

async function saveMcp() {
  if (!(await persistMcp())) return
  ElMessage.success('已保存')
  mcpDialog.open = false
  await loadMcp()
}

const REFRESH_TEXT: Record<McpCredentialRefreshStatus, string> = {
  refreshed: '已刷新',
  unchanged: '脚本输出与当前值一致',
  cooldown: '刚刷新过，已复用当前值',
  'dry-run': '脚本可用',
}

/** 手动刷新：跳过冷却窗口。只更新服务配置；各会话在下一回合开始时用上新值。 */
async function refreshCredential(row: McpServer) {
  refreshing.value = row.id
  try {
    const r = await refreshMcpCredential(row.id, { force: true })
    ElMessage.success(`${REFRESH_TEXT[r.status]}：${r.header} = ${r.headerValue}（v${r.version}）`)
    await loadMcp()
  } catch (e: any) {
    ElMessage.error(e?.response?.data?.error || '刷新失败')
  } finally {
    refreshing.value = null
  }
}

/** 测试脚本：先把表单保存成当前配置，再试跑一次（不写回请求头）。 */
async function testCredential() {
  if (!(await persistMcp()) || !mcpDialog.id) return
  try {
    const r = await refreshMcpCredential(mcpDialog.id, { dryRun: true })
    ElMessage.success(`脚本可用，输出（脱敏）：${r.headerValue}`)
    await loadMcp()
  } catch (e: any) {
    ElMessage.error(e?.response?.data?.error || '测试失败')
  }
}

async function toggleMcp(row: McpServer, enabled: boolean) {
  try {
    await updateMcpServer(row.id, { ...row, enabled })
    row.enabled = enabled
  } catch (e: any) {
    ElMessage.error(e?.response?.data?.error || '更新失败')
  }
}

async function removeMcp(row: McpServer) {
  try {
    await ElMessageBox.confirm(`确认删除 MCP 服务「${row.name}」？`, '删除确认', { type: 'warning' })
  } catch { return }
  try {
    await deleteMcpServer(row.id)
    ElMessage.success('已删除')
    await loadMcp()
  } catch (e: any) {
    ElMessage.error(e?.response?.data?.error || '删除失败')
  }
}

onMounted(() => {
  loadMcp()
  checkInternalHealth()
})
</script>

<style scoped>
.mcp-card {
  margin-top: 16px;
}

.mcp-card__header {
  display: flex;
  align-items: center;
}

.mcp-card__header h2 {
  margin: 0;
  font-size: 16px;
}

.hint {
  margin-left: 8px;
  color: var(--el-text-color-secondary);
  font-size: 13px;
}

.hint--block {
  margin: 0 0 12px;
  display: block;
}

.mono {
  font-family: var(--el-font-family-mono, monospace);
  font-size: 12px;
  word-break: break-all;
}

/* 平台内置 MCP 管理节：开关 + 连接健康，位于外部服务表格上方 */
.internal-mcp {
  border: 1px dashed var(--el-border-color);
  border-radius: 8px;
  padding: 10px 12px;
  margin-bottom: 14px;
  background: var(--el-fill-color-lighter);
}
.internal-mcp__row {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}
.internal-mcp__name {
  font-weight: 600;
}
.internal-mcp__url {
  color: var(--el-text-color-secondary);
}
.internal-mcp__desc {
  margin-top: 6px;
  font-size: 12px;
  color: var(--el-text-color-secondary);
  line-height: 1.5;
}

/* 外部服务表格的「凭据」列：托管标记 + 版本 + 手动刷新 */
.cred-cell {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}

.cred-cell__meta {
  font-size: 12px;
  color: var(--el-text-color-secondary);
}

.cred-cell__error {
  font-size: 12px;
  color: var(--el-color-danger);
}

.cred-cell__none {
  color: var(--el-text-color-placeholder);
}
</style>
